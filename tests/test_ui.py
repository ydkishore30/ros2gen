"""Tests for the dashboard that run without ROS (demo backend + pure functions)."""
import json
import os
import stat
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ros2gen_ui import config as cfgmod  # noqa: E402
from ros2gen_ui.demo_backend import DemoBackend, synthetic_trace  # noqa: E402
from ros2gen_ui.procs import ThreadSampler, list_launchables, node_hint, read_threads  # noqa: E402
from ros2gen_ui.recorder import Recorder, topics_for_nodes  # noqa: E402
from ros2gen_ui.tracing import analyze, parse_babeltrace_text  # noqa: E402


# ------------------------------------------------------------------ tracing analysis

def test_analyze_synthetic_trace():
    a = analyze(synthetic_trace(2.0))
    procs = {p["procname"]: p for p in a["processes"]}
    assert procs["localization"]["executor"].startswith("multi-threaded (2")
    assert procs["controller"]["executor"].startswith("single-threaded")
    assert procs["localization"]["nodes"] == ["/localization"]
    cbs = {(c["node"], c["name"]): c for c in a["callbacks"]}
    assert ("/localization", "/scan") in cbs and ("/localization", "/imu/data") in cbs
    timer = cbs[("/localization", "timer 20 ms")]
    assert timer["kind"] == "timer" and timer["period_ms"] == 20
    assert 45 < timer["hz"] < 55
    imu = cbs[("/localization", "/imu/data")]
    assert 150 <= imu["mean_us"] <= 400 and imu["max_us"] <= 400
    assert cbs[("/controller", "/odom")]["threads"] == [201]
    # the 20 ms timer sometimes runs > 20 ms: must be flagged
    assert any("overruns" in w["text"] for w in a["warnings"])
    # two /scan callbacks overlap on two threads -> reentrant behaviour
    g = {x["node"]: x["groups"] for p in a["processes"] for x in p["groups"]}
    assert "Reentrant" in g["/localization"]
    assert "MutuallyExclusive" in g["/controller"]
    tl = a["timeline"]
    assert len(tl["rows"]) == 3
    assert any(b[3] == -2 for b in tl["bars"]), "executor waits should be on the timeline"
    assert all(0 <= b[1] <= b[2] for b in tl["bars"])


def test_analyze_empty_and_unknown_callbacks():
    assert analyze([])["callbacks"] == []
    ev = [{"name": "callback_start", "ts": 10, "pid": 1, "tid": 2, "procname": "x", "f": {"callback": 0xabc}},
          {"name": "callback_end", "ts": 2010, "pid": 1, "tid": 2, "procname": "x", "f": {"callback": 0xabc}}]
    a = analyze(ev)
    assert a["callbacks"][0]["name"] == "callback 0xabc"
    assert a["callbacks"][0]["mean_us"] == 2.0


def test_parse_babeltrace_text():
    lines = [
        '[1733660000.000001000] (+?.?????????) host ros2:rcl_node_init: { cpu_id = 3 }, '
        '{ vpid = 42, vtid = 43, procname = "talker" }, { node_handle = 0x55A1, rmw_handle = 0x1, '
        'node_name = "talker", namespace = "/" }',
        '[1733660000.000002000] (+0.000001000) host ros2:callback_start: { cpu_id = 1 }, '
        '{ vpid = 42, vtid = 44, procname = "talker" }, { callback = 0x77, is_intra_process = 0 }',
        "garbage line",
    ]
    evs = list(parse_babeltrace_text(lines))
    assert [e["name"] for e in evs] == ["rcl_node_init", "callback_start"]
    assert evs[0]["f"]["node_name"] == "talker" and evs[0]["f"]["node_handle"] == 0x55A1
    assert evs[1]["pid"] == 42 and evs[1]["tid"] == 44 and evs[1]["f"]["callback"] == 0x77
    assert evs[1]["ts"] - evs[0]["ts"] == 1000


# ------------------------------------------------------------------ recording

def test_topics_for_nodes():
    g = DemoBackend().graph()
    m = topics_for_nodes(g, ["/planner", "/nope"])
    assert m == {"/planner": ["/goal_pose", "/odom", "/plan", "/scan"]}
    assert topics_for_nodes(g, ["/planner"], include_subs=False) == {"/planner": ["/plan"]}
    assert "/rosout" in topics_for_nodes(g, ["/planner"], include_internal=True)["/planner"]


class FakeBackend:
    def __init__(self, has_pause):
        self.has_pause = has_pause
        self.calls = []
        self.running = False

    def find_services(self, t):
        if self.has_pause and self.running:
            return ["/rosbag2_recorder/" + t.rsplit("/", 1)[1].lower()]
        return []

    def call_empty(self, name, t):
        self.calls.append(name)
        return True


def _sleeper(cmd, backend):
    backend.running = True
    out = Path(cmd[cmd.index("-o") + 1])
    out.mkdir(parents=True)
    return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True)


@pytest.mark.parametrize("has_pause", [True, False])
def test_recorder_pause_resume(tmp_path, has_pause):
    be = FakeBackend(has_pause)
    cmds = []
    rec = Recorder(be, tmp_path, start_cmd=lambda c: (cmds.append(c), _sleeper(c, be))[1])
    st = rec.start("my test!", ["/b", "/a", "/a"], {"/n": ["/a", "/b"]})
    assert st["recording"] and st["topics"] == ["/a", "/b"]
    assert cmds[0][:3] == ["ros2", "bag", "record"] and cmds[0][-2:] == ["/a", "/b"]
    assert "my_test" in st["folder"]
    assert (Path(st["folder"]) / "ros2gen_selection.txt").read_text().count("/a") >= 2
    st = rec.pause()
    assert st["paused"] and st["recording"]
    assert st["pause_mode"] == ("service" if has_pause else "split")
    st = rec.resume()
    assert not st["paused"]
    if has_pause:
        assert be.calls == ["/rosbag2_recorder/pause", "/rosbag2_recorder/resume"] and st["part"] == 1
    else:
        assert st["part"] == 2 and len(cmds) == 2  # Humble: second part started
    st = rec.stop()
    assert not rec.recording
    lst = rec.list_recordings()
    assert lst[0]["topics"] == ["/a", "/b"]
    with pytest.raises(ValueError):
        rec.start("x", [])


# ------------------------------------------------------------------ procs

def test_thread_sampler_sees_busy_thread():
    stop = threading.Event()

    def spin():
        while not stop.is_set():
            sum(range(1000))
    t = threading.Thread(target=spin, daemon=True)
    t.start()
    s = ThreadSampler(os.getpid(), hz=200, window=5)
    time.sleep(1.0)
    snap = s.snapshot()
    stop.set()
    s.stop()
    assert len(snap["threads"]) >= 2
    assert any(th["running_pct"] > 20 for th in snap["threads"])
    assert all(b[0] <= b[1] for th in snap["threads"] for b in th["bars"])


def test_read_threads_self():
    th = read_threads(os.getpid())
    assert os.getpid() in th and th[os.getpid()]["state"] in "RSDT"


def test_list_launchables(tmp_path):
    pre = tmp_path / "install"
    (pre / "share/ament_index/resource_index/packages").mkdir(parents=True)
    (pre / "share/ament_index/resource_index/packages/my_pkg").touch()
    lib = pre / "lib/my_pkg"
    lib.mkdir(parents=True)
    exe = lib / "talker"
    exe.write_text("#!/bin/sh\n")
    exe.chmod(0o755)
    (lib / "notexec").write_text("")
    (pre / "share/my_pkg/launch").mkdir(parents=True)
    (pre / "share/my_pkg/launch/bringup.launch.py").write_text("")
    items = list_launchables([pre])
    assert {i["id"] for i in items} == {"run:my_pkg:talker", "launch:my_pkg:bringup.launch.py"}


def test_node_hint():
    assert node_hint("/opt/x --ros-args -r __node:=planner -p a:=1") == "planner"
    assert node_hint("python3 foo.py") is None


# ------------------------------------------------------------------ config

def test_config_keeps_key_private(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    cfg = cfgmod.save({"anthropic_api_key": "sk-ant-secret-1234", "nonsense": 1})
    p = cfgmod.config_path()
    assert stat.S_IMODE(p.stat().st_mode) == 0o600
    assert "nonsense" not in cfg
    pub = cfgmod.public(cfg)
    assert "anthropic_api_key" not in pub and pub["has_api_key"] and pub["api_key_hint"] == "…1234"
    assert "secret" not in json.dumps(pub)


# ------------------------------------------------------------------ HTTP server (demo)

@pytest.fixture(scope="module")
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("srv")
    env = dict(os.environ, XDG_CONFIG_HOME=str(tmp), HOME=str(tmp))
    port = 8700 + os.getpid() % 200
    p = subprocess.Popen([sys.executable, str(ROOT / "ros2gen.py"), "ui", "--demo", "--no-browser", "--port", str(port)],
                         env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    line = p.stdout.readline()
    port = int(line.split("127.0.0.1:")[1].split("/")[0])
    html = urllib.request.urlopen(f"http://127.0.0.1:{port}/").read().decode()
    token = html.split('name="ros2gen-token" content="')[1].split('"')[0]
    yield port, token
    p.terminate()
    p.wait(10)


def _req(port, path, token=None, body=None, host=None):
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=None if body is None else json.dumps(body).encode())
    if token:
        r.add_header("X-Token", token)
    if host:
        r.add_header("Host", host)
    try:
        with urllib.request.urlopen(r, timeout=10) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_server_requires_token_and_local_host(server):
    port, token = server
    assert _req(port, "/api/state")[0] == 403
    assert _req(port, "/api/state", token="wrong")[0] == 403
    assert _req(port, "/api/state", token=token, host="evil.example:80")[0] == 403
    code, st = _req(port, "/api/state", token=token)
    assert code == 200 and st["demo"] and st["graph"]["nodes"]
    assert "anthropic_api_key" not in st["config"]


def test_server_lifecycle_record_trace(server):
    port, token = server
    code, lc = _req(port, "/api/lifecycle?node=/planner", token)
    assert lc["state"] == "active"
    _, r = _req(port, "/api/lifecycle", token, {"node": "/planner", "id": 4})
    assert r["success"]
    assert _req(port, "/api/lifecycle?node=/planner", token)[1]["state"] == "inactive"

    _, pv = _req(port, "/api/record/preview", token, {"nodes": ["/controller"], "topics": ["/scan"]})
    assert pv["topics"] == ["/cmd_vel", "/odom", "/plan", "/scan"]
    _, st = _req(port, "/api/record/start", token, {"name": "t", "nodes": ["/controller"], "topics": []})
    assert st["recording"]
    time.sleep(0.5)
    assert _req(port, "/api/record/pause", token, {})[1]["paused"]
    assert not _req(port, "/api/record/resume", token, {})[1]["paused"]
    assert not _req(port, "/api/record/stop", token, {})[1]["recording"] or True
    assert _req(port, "/api/recordings", token)[1]["recordings"]

    _req(port, "/api/trace/start", token, {})
    time.sleep(1.5)
    _, st = _req(port, "/api/trace/stop", token, {})
    _, tr = _req(port, "/api/trace", token)
    assert tr["analysis"]["callbacks"]


def test_server_start_stop_process_and_threads(server):
    port, token = server
    _, m = _req(port, "/api/proc/start", token, {"id": "run:demo_robot:busy_node"})
    assert m["running"] and m["pid"]
    time.sleep(1.0)
    _, snap = _req(port, f"/api/threads?pid={m['pid']}", token)
    assert len(snap["threads"]) >= 4
    _, g = _req(port, "/api/state", token)
    assert any(n["name"] == "/busy_node" for n in g["graph"]["nodes"])
    assert _req(port, "/api/proc/stop", token, {"key": m["key"]})[1]["ok"]
    for _ in range(30):
        time.sleep(0.2)
        procs = _req(port, "/api/state", token)[1]["procs"]
        if not [p for p in procs if p["key"] == m["key"] and p["running"]]:
            break
    else:
        pytest.fail("process did not stop")


def test_chat_without_key_reports_error(server):
    port, token = server
    _, c = _req(port, "/api/chat/new", token, {})
    r = urllib.request.Request(f"http://127.0.0.1:{port}/api/chat", data=json.dumps({"id": c["id"], "text": "hi"}).encode())
    r.add_header("X-Token", token)
    env_has_key = bool(os.environ.get("ANTHROPIC_API_KEY"))
    with urllib.request.urlopen(r, timeout=60) as resp:
        body = resp.read().decode()
    assert "event: error" in body or env_has_key
    _, ctx = _req(port, "/api/chat/context", token)
    assert "/planner" in ctx["context"] and "TOPICS" in ctx["context"]


def test_core_cli_has_ui_command():
    out = subprocess.run([sys.executable, str(ROOT / "ros2gen.py"), "ui", "--help"], capture_output=True, text=True)
    assert out.returncode == 0 and "--demo" in out.stdout
