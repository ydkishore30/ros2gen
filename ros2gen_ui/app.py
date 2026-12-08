"""HTTP server for the dashboard (standard library only) and the glue between parts.

Listens on 127.0.0.1 only. Every API call needs the per-run token that is
embedded in the page, so other websites open in the same browser can't start
processes or read data through it.
"""
from __future__ import annotations

import json
import mimetypes
import os
import queue
import secrets
import shutil
import sys
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import config as cfgmod
from .chat import ChatManager, build_context
from .procs import ProcessManager, SamplerPool, list_launchables, ros_processes
from .recorder import Recorder, topics_for_nodes
from .tracing import TraceSession

STATIC = Path(__file__).parent / "static"


class DemoTraceSession(TraceSession):
    """Demo: 'tracing' feeds synthetic events through the real analyzer."""

    def _check_tracetools(self):
        self._tracing_status = "enabled"

    def availability(self):
        return {"available": True, "lttng": True, "reader": "demo", "tracetools": "demo", "problems": []}

    def start(self):
        self.active, self.started, self.error = True, time.time(), None
        self.name, self.path = "demo", None
        self._stop.clear()
        threading.Thread(target=self._demo_loop, daemon=True).start()
        return self.status()

    def _demo_loop(self):
        from .demo_backend import synthetic_trace
        while not self._stop.wait(1.0):
            self.load_events(synthetic_trace(min(time.time() - self.started, 20.0)))

    def stop(self):
        self._stop.set()
        from .demo_backend import synthetic_trace
        self.load_events(synthetic_trace(max(1.0, min(time.time() - self.started, 20.0))))
        self.active = False
        return self.status()


class App:
    def __init__(self, demo: bool = False, workspace: str | None = None):
        self.cfg = cfgmod.load()
        self.demo = demo
        self.workspace = workspace or os.getcwd()
        self.token = secrets.token_urlsafe(24)
        self.backend_error = None
        if demo:
            from .demo_backend import DemoBackend
            self.backend = DemoBackend()
        else:
            try:
                from .ros_backend import RosBackend
                self.backend = RosBackend()
            except ImportError as e:
                sys.exit("[ros2gen ui] rclpy not found (%s).\n"
                         "Source ROS first, e.g.  source /opt/ros/$ROS_DISTRO/setup.bash\n"
                         "If you installed with pipx, install with --system-site-packages.\n"
                         "To try the UI without ROS:  ros2gen ui --demo" % e)
        self.backend.measure_rates = bool(self.cfg.get("measure_rates", True))
        self.procs = ProcessManager()
        self.samplers = SamplerPool()
        self.trace = (DemoTraceSession if demo else TraceSession)(Path(self.cfg["traces_dir"]))
        rec_dir = Path(self.cfg["recordings_dir"])
        if demo:
            self.recorder = Recorder(self.backend, rec_dir, start_cmd=self._demo_bag)
            self.backend.recorder_running = lambda: self.recorder.proc is not None and self.recorder.proc.poll() is None
        else:
            self.recorder = Recorder(self.backend, rec_dir)
        self.chat = ChatManager(cfgmod.load)
        self._known_nodes: set[str] = set()
        self._launch_cache = None

    # -- demo helpers
    def _demo_bag(self, cmd):
        import subprocess
        out = Path(cmd[cmd.index("-o") + 1])
        out.mkdir(parents=True, exist_ok=True)
        script = ("import time,sys,os\nout=sys.argv[1]\nprint('[INFO] [rosbag2_recorder]: demo recording to',out,flush=True)\n"
                  "f=open(os.path.join(out,'demo_0.mcap'),'ab')\n"
                  "while True:\n f.write(b'x'*20000); f.flush(); time.sleep(0.5)\n")
        return subprocess.Popen([sys.executable, "-u", "-c", script, str(out)], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, start_new_session=True, text=True)

    def launchables(self):
        if self.demo:
            from .demo_backend import LAUNCHABLES
            return LAUNCHABLES
        if self._launch_cache is None or time.time() - self._launch_cache[0] > 10:
            self._launch_cache = (time.time(), list_launchables())
        return self._launch_cache[1]

    def start_process(self, item_id: str):
        kind, package, name = item_id.split(":", 2)
        if self.demo:
            from .demo_backend import fake_cmd
            m = self.procs.start_cmd(fake_cmd(kind, package, name), f"{package}/{name}")
            node = "/" + name.split(".")[0]
            self.backend.add_process_nodes(node)
            m.nodes = [node]
            return m
        if not shutil.which("ros2"):
            raise RuntimeError("`ros2` command not found; source your ROS setup first")
        m = self.procs.start(kind, package, name)
        m.known_before = set(self._known_nodes)
        return m

    def tick(self, g: dict):
        """Associate nodes that appear after a dashboard start with that process."""
        names = {n["name"] for n in g["nodes"]}
        new = names - self._known_nodes
        if new and not self.demo:
            recent = [m for m in self.procs.procs.values() if m.running and time.time() - m.started < 20]
            if len(recent) == 1:
                recent[0].nodes = sorted(set(recent[0].nodes) | new)
        self._known_nodes = names
        if self.demo:
            for m in list(self.procs.procs.values()):
                if not m.running:
                    for n in m.nodes:
                        self.backend.remove_process_nodes(n)

    def snapshot(self) -> dict:
        g = self.backend.graph()
        self.tick(g)
        return {"graph": g, "procs": self.procs.list(), "recorder": self.recorder.status(),
                "trace": self.trace.status(), "trace_rev": len(self.trace.events) if self.trace.analysis else 0}

    def shutdown(self):
        try:
            if self.recorder.recording:
                self.recorder.stop()
            if self.trace.active:
                self.trace.stop()
            self.procs.stop_all()
        finally:
            self.backend.shutdown()


def make_handler(app: App, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "ros2gen-ui"

        def log_message(self, fmt, *args):  # quiet
            if os.environ.get("ROS2GEN_UI_DEBUG"):
                super().log_message(fmt, *args)

        # ---- helpers
        def _json(self, obj, code=200):
            body = json.dumps(obj, default=str).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _err(self, msg, code=400):
            self._json({"error": str(msg)}, code)

        def _body(self) -> dict:
            n = int(self.headers.get("Content-Length") or 0)
            if not n:
                return {}
            return json.loads(self.rfile.read(n).decode() or "{}")

        def _authorized(self, qs) -> bool:
            if self.headers.get("Host") not in allowed_hosts:
                return False
            tok = self.headers.get("X-Token") or (qs.get("token") or [""])[0]
            return secrets.compare_digest(tok, app.token)

        def _sse_start(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "close")
            self.end_headers()
            self.close_connection = True

        def _sse(self, event: str, data) -> bool:
            try:
                self.wfile.write(f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n".encode())
                self.wfile.flush()
                return True
            except (BrokenPipeError, ConnectionResetError, OSError):
                return False

        # ---- routing
        def do_GET(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            if u.path in ("/", "/index.html"):
                if self.headers.get("Host") not in allowed_hosts:
                    return self._err("bad host", 403)
                html = (STATIC / "index.html").read_text().replace("__TOKEN__", app.token)
                body = html.encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return self.wfile.write(body)
            if u.path.startswith("/static/"):
                f = (STATIC / u.path[len("/static/"):]).resolve()
                if STATIC.resolve() not in f.parents or not f.is_file():
                    return self._err("not found", 404)
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", mimetypes.guess_type(f.name)[0] or "application/octet-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
            if not u.path.startswith("/api/"):
                return self._err("not found", 404)
            if not self._authorized(qs):
                return self._err("unauthorized", 403)
            try:
                return self.api_get(u.path, qs)
            except Exception as e:
                return self._err(e, 500)

        def do_POST(self):
            u = urlparse(self.path)
            qs = parse_qs(u.query)
            if not self._authorized(qs):
                return self._err("unauthorized", 403)
            try:
                body = self._body()
            except ValueError:
                return self._err("bad json")
            try:
                return self.api_post(u.path, body)
            except (KeyError, ValueError, RuntimeError, TimeoutError, FileExistsError) as e:
                return self._err(e, 400)
            except Exception as e:
                return self._err(f"{type(e).__name__}: {e}", 500)

        def api_get(self, path, qs):
            q = lambda k, d=None: (qs.get(k) or [d])[0]  # noqa
            if path == "/api/state":
                return self._json({"config": cfgmod.public(cfgmod.load()), "demo": app.demo,
                                   "workspace": app.workspace, "launchables": app.launchables(),
                                   "trace_availability": app.trace.availability(),
                                   "recordings": app.recorder.list_recordings(), **app.snapshot()})
            if path == "/api/stream":
                self._sse_start()
                last_rev = -1
                while True:
                    snap = app.snapshot()
                    if not self._sse("snapshot", snap):
                        return
                    if snap["trace_rev"] != last_rev and app.trace.analysis:
                        last_rev = snap["trace_rev"]
                        if not self._sse("trace", app.trace.analysis):
                            return
                    time.sleep(1.0)
            if path == "/api/echo":
                topic = q("topic")
                h = app.backend.echo_open(topic)
                self._sse_start()
                try:
                    self._sse("info", {"topic": topic, "type": h["type"]})
                    while True:
                        try:
                            m = h["queue"].get(timeout=2.0)
                        except queue.Empty:
                            if not self._sse("ping", {}):
                                return
                            continue
                        if not self._sse("msg", m):
                            return
                finally:
                    app.backend.echo_close(h)
            if path == "/api/lifecycle":
                return self._json(app.backend.lifecycle(q("node")))
            if path == "/api/proc/log":
                m = app.procs.procs.get(q("key"))
                return self._json({"log": list(m.log) if m else []})
            if path == "/api/ros_processes":
                procs = [p for p in ros_processes()]
                if app.demo:  # demo processes are plain python: list the dashboard's own children
                    procs = [{"pid": p["pid"], "comm": p["label"], "cmdline": p["label"], "threads": None,
                              "node_hint": (p["nodes"] or [None])[0]} for p in app.procs.list() if p["running"]]
                    procs.append({"pid": os.getpid(), "comm": "ros2gen-ui (this dashboard)", "cmdline": "",
                                  "threads": None, "node_hint": None})
                return self._json({"processes": procs})
            if path == "/api/threads":
                pid = int(q("pid"))
                if not Path(f"/proc/{pid}").exists():
                    return self._err(f"process {pid} is not running", 404)
                return self._json(app.samplers.get(pid).snapshot(float(q("since")) if q("since") else None))
            if path == "/api/trace":
                return self._json({"status": app.trace.status(), "availability": app.trace.availability(),
                                   "analysis": app.trace.analysis})
            if path == "/api/recordings":
                return self._json({"recordings": app.recorder.list_recordings()})
            if path == "/api/chat/context":
                focus = json.loads(q("focus") or "null")
                return self._json({"context": build_context(app, focus)})
            if path == "/api/config":
                return self._json(cfgmod.public(cfgmod.load()))
            return self._err("not found", 404)

        def api_post(self, path, b):
            if path == "/api/proc/start":
                m = app.start_process(b["id"])
                return self._json(m.info())
            if path == "/api/proc/stop":
                return self._json({"ok": app.procs.stop(b["key"])})
            if path == "/api/proc/forget":
                app.procs.forget(b["key"])
                return self._json({"ok": True})
            if path == "/api/lifecycle":
                return self._json(app.backend.lifecycle_transition(b["node"], int(b["id"])))
            if path == "/api/trace/start":
                return self._json(app.trace.start())
            if path == "/api/trace/stop":
                return self._json(app.trace.stop())
            if path == "/api/record/preview":
                g = app.backend.graph()
                m = topics_for_nodes(g, b.get("nodes", []), b.get("include_subs", True))
                topics = sorted(set(sum(m.values(), [])) | set(b.get("topics", [])))
                return self._json({"by_node": m, "topics": topics})
            if path == "/api/record/start":
                g = app.backend.graph()
                m = topics_for_nodes(g, b.get("nodes", []), b.get("include_subs", True))
                topics = sorted(set(sum(m.values(), [])) | set(b.get("topics", [])))
                sources = dict(m)
                if b.get("topics"):
                    sources["picked topics"] = sorted(b["topics"])
                return self._json(app.recorder.start(b.get("name", ""), topics, sources))
            if path == "/api/record/pause":
                return self._json(app.recorder.pause())
            if path == "/api/record/resume":
                return self._json(app.recorder.resume())
            if path == "/api/record/stop":
                return self._json(app.recorder.stop())
            if path == "/api/config":
                allowed = {k: v for k, v in b.items() if k in cfgmod.DEFAULTS}
                if "anthropic_api_key" in allowed and not allowed["anthropic_api_key"]:
                    del allowed["anthropic_api_key"]  # empty field = keep the stored key
                if b.get("clear_api_key"):
                    allowed["anthropic_api_key"] = ""
                cfg = cfgmod.save(allowed)
                app.backend.measure_rates = bool(cfg.get("measure_rates", True))
                return self._json(cfgmod.public(cfg))
            if path == "/api/chat/new":
                return self._json({"id": app.chat.new()})
            if path == "/api/chat":
                ctx = build_context(app, b.get("focus"))
                self._sse_start()
                for kind, data in app.chat.stream(b["id"], b["text"], ctx):
                    if not self._sse(kind, data):
                        return
                return
            return self._err("not found", 404)

    return H


def run(port: int = 8642, demo: bool = False, open_browser: bool = True, workspace: str | None = None):
    app = App(demo=demo, workspace=workspace)
    srv = None
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), make_handler(app, p))
            port = p
            break
        except OSError:
            continue
    if srv is None:
        sys.exit(f"[ros2gen ui] no free port in {port}..{port + 19}")
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{port}/"
    print(f"[ros2gen ui] dashboard running at {url}  ({'DEMO mode' if demo else 'ROS ' + app.backend.distro})")
    print("[ros2gen ui] press Ctrl-C here to close it")
    if open_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n[ros2gen ui] closing: stopping recordings, traces and processes started from the dashboard")
    finally:
        srv.server_close()
        app.shutdown()
