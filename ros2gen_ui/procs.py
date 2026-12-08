"""Processes: start/stop nodes and launch files, find running ROS processes,
and sample per-thread states from /proc (the no-tracing thread view)."""
from __future__ import annotations

import collections
import os
import signal
import subprocess
import threading
import time
from pathlib import Path

# ---------------------------------------------------------------- workspace


def workspace_prefixes() -> list[Path]:
    """Install prefixes from AMENT_PREFIX_PATH that are not the ROS install itself.
    These are the user's own (overlay) workspaces."""
    out = []
    for p in os.environ.get("AMENT_PREFIX_PATH", "").split(os.pathsep):
        if p and not p.startswith("/opt/ros") and Path(p).is_dir():
            out.append(Path(p))
    return out


def list_launchables(prefixes: list[Path] | None = None) -> list[dict]:
    """Executables and launch files of the packages in the user's workspaces."""
    items = []
    for prefix in prefixes if prefixes is not None else workspace_prefixes():
        idx = prefix / "share" / "ament_index" / "resource_index" / "packages"
        pkgs = sorted(p.name for p in idx.iterdir()) if idx.is_dir() else []
        if not pkgs and (prefix / "share" / prefix.name).is_dir():
            pkgs = [prefix.name]  # isolated install layout: install/<pkg>
        for pkg in pkgs:
            libdir = prefix / "lib" / pkg
            if libdir.is_dir():
                for f in sorted(libdir.iterdir()):
                    if f.is_file() and os.access(f, os.X_OK) and not f.name.endswith((".so", ".py")):
                        items.append({"kind": "run", "package": pkg, "name": f.name,
                                      "id": f"run:{pkg}:{f.name}"})
            ldir = prefix / "share" / pkg / "launch"
            if ldir.is_dir():
                for f in sorted(ldir.iterdir()):
                    if f.name.endswith((".launch.py", ".launch.xml", ".launch.yaml", "_launch.py")):
                        items.append({"kind": "launch", "package": pkg, "name": f.name,
                                      "id": f"launch:{pkg}:{f.name}"})
    seen, uniq = set(), []
    for i in items:
        if i["id"] not in seen:
            seen.add(i["id"])
            uniq.append(i)
    return uniq


# ---------------------------------------------------------------- managed processes


class Managed:
    def __init__(self, pid_key: str, cmd: list[str], label: str):
        self.key = pid_key
        self.cmd = cmd
        self.label = label
        self.log = collections.deque(maxlen=800)
        self.proc: subprocess.Popen | None = None
        self.started = time.time()
        self.ended: float | None = None
        self.nodes: list[str] = []      # graph nodes that appeared after it started

    @property
    def pid(self):
        return self.proc.pid if self.proc else None

    @property
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def info(self) -> dict:
        return {"key": self.key, "label": self.label, "cmd": " ".join(self.cmd), "pid": self.pid,
                "running": self.running, "returncode": None if self.running or not self.proc else self.proc.returncode,
                "started": self.started, "ended": self.ended, "nodes": self.nodes,
                "child_pids": child_pids(self.pid) if self.running else []}


def child_pids(pid: int | None) -> list[int]:
    """All descendants of pid (ros2 run/launch spawn the real node as a child)."""
    if not pid:
        return []
    parents: dict[int, list[int]] = collections.defaultdict(list)
    for d in Path("/proc").iterdir():
        if not d.name.isdigit():
            continue
        try:
            stat = (d / "stat").read_text()
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
            parents[ppid].append(int(d.name))
        except (OSError, ValueError, IndexError):
            pass
    out, todo = [], [pid]
    while todo:
        p = todo.pop()
        for c in parents.get(p, []):
            out.append(c)
            todo.append(c)
    return out


class ProcessManager:
    """Starts `ros2 run` / `ros2 launch` in their own process group so Stop can
    send Ctrl-C to everything they spawned."""

    def __init__(self, on_change=None):
        self.procs: dict[str, Managed] = {}
        self.lock = threading.Lock()
        self.on_change = on_change

    def start(self, kind: str, package: str, name: str, extra_args: list[str] | None = None,
              env: dict | None = None) -> Managed:
        if kind == "run":
            cmd = ["ros2", "run", package, name]
        elif kind == "launch":
            cmd = ["ros2", "launch", package, name]
        else:
            raise ValueError(f"unknown kind {kind}")
        cmd += extra_args or []
        return self.start_cmd(cmd, f"{package}/{name}", env=env)

    def start_cmd(self, cmd: list[str], label: str, env: dict | None = None) -> Managed:
        key = f"{label}#{int(time.time() * 1000) % 10_000_000}"
        m = Managed(key, cmd, label)
        full_env = dict(os.environ)
        full_env.setdefault("RCUTILS_COLORIZED_OUTPUT", "0")
        full_env["PYTHONUNBUFFERED"] = "1"
        full_env.update(env or {})
        m.proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL, start_new_session=True,
                                  env=full_env, text=True, bufsize=1, errors="replace")
        with self.lock:
            self.procs[key] = m
        threading.Thread(target=self._pump, args=(m,), daemon=True).start()
        return m

    def _pump(self, m: Managed):
        assert m.proc and m.proc.stdout
        for line in m.proc.stdout:
            m.log.append(line.rstrip("\n"))
        m.proc.wait()
        m.ended = time.time()
        m.log.append(f"[ros2gen] process exited with code {m.proc.returncode}")
        if self.on_change:
            self.on_change()

    def stop(self, key: str, timeout: float = 6.0) -> bool:
        m = self.procs.get(key)
        if not m or not m.running:
            return False
        threading.Thread(target=stop_group, args=(m.proc, timeout), daemon=True).start()
        return True

    def forget(self, key: str):
        with self.lock:
            m = self.procs.get(key)
            if m and not m.running:
                del self.procs[key]

    def list(self) -> list[dict]:
        with self.lock:
            return [m.info() for m in self.procs.values()]

    def stop_all(self):
        for m in list(self.procs.values()):
            if m.running:
                stop_group(m.proc, 4.0)


def stop_group(proc: subprocess.Popen, timeout: float = 6.0):
    """Ctrl-C the whole group, then SIGTERM, then SIGKILL."""
    for sig, wait in ((signal.SIGINT, timeout), (signal.SIGTERM, 3.0), (signal.SIGKILL, 2.0)):
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        try:
            proc.wait(wait)
            return
        except subprocess.TimeoutExpired:
            continue


# ---------------------------------------------------------------- ROS process discovery

ROS_LIB_MARKERS = ("librcl.so", "_rclpy_pybind11", "librclcpp.so")


def ros_processes() -> list[dict]:
    """Processes of this user that have the ROS client library loaded."""
    out = []
    me = os.getpid()
    for d in Path("/proc").iterdir():
        if not d.name.isdigit() or int(d.name) == me:
            continue
        try:
            maps = (d / "maps").read_text(errors="replace")
        except OSError:
            continue
        if not any(mk in maps for mk in ROS_LIB_MARKERS):
            continue
        try:
            cmdline = (d / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace").strip()
            comm = (d / "comm").read_text().strip()
            nthreads = len(list((d / "task").iterdir()))
        except OSError:
            continue
        # ros2 CLI daemons are ROS processes but not robot nodes
        if "ros2cli.daemon" in cmdline or "_ros2_daemon" in cmdline:
            continue
        out.append({"pid": int(d.name), "comm": comm, "cmdline": cmdline[:300], "threads": nthreads,
                    "node_hint": node_hint(cmdline)})
    return sorted(out, key=lambda p: p["pid"])


def node_hint(cmdline: str) -> str | None:
    """`__node:=name` remaps say which node a process is; ros2 launch adds them."""
    for part in cmdline.split():
        if part.startswith("__node:=") or part.startswith("__name:="):
            return part.split(":=", 1)[1]
    return None


# ---------------------------------------------------------------- /proc thread sampler


def read_threads(pid: int) -> dict[int, dict]:
    """tid -> {name, state, cpu_ticks} for one process."""
    out = {}
    task = Path(f"/proc/{pid}/task")
    try:
        tids = [int(t.name) for t in task.iterdir()]
    except OSError:
        return out
    for tid in tids:
        try:
            stat = (task / str(tid) / "stat").read_text()
        except OSError:
            continue
        lp, rp = stat.find("("), stat.rfind(")")
        name = stat[lp + 1:rp]
        rest = stat[rp + 2:].split()
        state = rest[0]
        utime, stime = int(rest[11]), int(rest[12])
        out[tid] = {"name": name, "state": state, "ticks": utime + stime}
    return out


class ThreadSampler:
    """Samples thread states of one process at `hz` and keeps the last `window` seconds.

    State letters from /proc: R running, S sleeping (waiting for work / blocked on a
    lock or condition), D uninterruptible (blocked on I/O), others rare.
    Without ros2_tracing this is the honest best we can see from outside."""

    def __init__(self, pid: int, hz: float = 100.0, window: float = 10.0):
        self.pid = pid
        self.period = 1.0 / hz
        self.window = window
        self.samples: collections.deque = collections.deque(maxlen=int(hz * window))
        self.names: dict[int, str] = {}
        self.last_ticks: dict[int, tuple[float, int]] = {}
        self.cpu: dict[int, float] = {}
        self.alive = True
        self.last_used = time.time()
        self._stop = threading.Event()
        self.clk = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        n = 0
        while not self._stop.is_set():
            t = time.time()
            th = read_threads(self.pid)
            if not th:
                self.alive = False
                break
            self.samples.append((t, {tid: v["state"] for tid, v in th.items()}))
            for tid, v in th.items():
                self.names[tid] = v["name"]
            n += 1
            if n % 20 == 0:  # cpu % every ~0.2 s
                for tid, v in th.items():
                    prev = self.last_ticks.get(tid)
                    if prev:
                        dt = t - prev[0]
                        if dt > 0:
                            self.cpu[tid] = 100.0 * (v["ticks"] - prev[1]) / self.clk / dt
                    self.last_ticks[tid] = (t, v["ticks"])
            if time.time() - self.last_used > 30:  # nobody is looking
                break
            self._stop.wait(max(0.0, self.period - (time.time() - t)))
        self.alive = False

    def stop(self):
        self._stop.set()

    def snapshot(self, since: float | None = None) -> dict:
        """Run-length encode states into bars per thread for the timeline."""
        self.last_used = time.time()
        for _ in range(20):  # a brand-new sampler: wait for its first samples
            if len(self.samples) >= 2 or not self.alive:
                break
            time.sleep(0.02)
        samples = list(self.samples)
        if since:
            samples = [s for s in samples if s[0] >= since]
        bars: dict[int, list] = collections.defaultdict(list)
        open_: dict[int, list] = {}
        for t, states in samples:
            for tid, st in states.items():
                cur = open_.get(tid)
                if cur and cur[2] == st:
                    cur[1] = t + self.period
                else:
                    if cur:
                        bars[tid].append(cur)
                    open_[tid] = [t, t + self.period, st]
            for tid in list(open_):
                if tid not in states:
                    bars[tid].append(open_.pop(tid))
        for tid, cur in open_.items():
            bars[tid].append(cur)
        threads = []
        for tid in sorted(self.names):
            b = bars.get(tid, [])
            run = sum(e - s for s, e, st in b if st == "R")
            blk = sum(e - s for s, e, st in b if st == "D")
            span = (samples[-1][0] - samples[0][0]) if len(samples) > 1 else 0
            threads.append({"tid": tid, "name": self.names[tid], "cpu": round(self.cpu.get(tid, 0.0), 1),
                            "running_pct": round(100 * run / span, 1) if span else 0,
                            "blocked_pct": round(100 * blk / span, 1) if span else 0,
                            "bars": [[round(s, 4), round(e, 4), st] for s, e, st in b]})
        return {"pid": self.pid, "alive": self.alive, "t0": samples[0][0] if samples else None,
                "t1": samples[-1][0] if samples else None, "threads": threads}


class SamplerPool:
    def __init__(self):
        self.samplers: dict[int, ThreadSampler] = {}
        self.lock = threading.Lock()

    def get(self, pid: int) -> ThreadSampler:
        with self.lock:
            s = self.samplers.get(pid)
            if s is None or not s.alive:
                s = ThreadSampler(pid)
                self.samplers[pid] = s
            return s
