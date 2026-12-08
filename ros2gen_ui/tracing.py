"""Thread tracking with ros2_tracing (LTTng).

Control: plain `lttng` commands, the same on Humble and Jazzy.
Read:    babeltrace2 Python bindings (bt2), or the `babeltrace2` command as a fallback.
Analyze: pure Python over a list of events (unit-tested without ROS).

Live view: while tracing, the session is rotated every couple of seconds
(`lttng rotate`), and each finished chunk is read and added to the analysis.
"""
from __future__ import annotations

import collections
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path

ROS_EVENTS = "ros2:*"
CONTEXT = ["vpid", "vtid", "procname"]

INSTALL_HELP = {
    "lttng": "LTTng is not installed. Install it with:\n"
             "  sudo apt install lttng-tools liblttng-ust-dev python3-lttng python3-babeltrace babeltrace2",
    "reader": "No trace reader found. Install it with:\n  sudo apt install python3-bt2 babeltrace2",
    "humble": "On Humble the apt ROS packages are built WITHOUT tracepoints. Build tracetools in your "
              "workspace once (after installing LTTng):\n"
              "  cd ~/ros2_ws/src && git clone -b humble https://github.com/ros2/ros2_tracing.git\n"
              "  cd .. && colcon build --packages-up-to tracetools\n"
              "then source the workspace and check: ros2 run tracetools status",
    "disabled": "ros2_tracing reports 'Tracing disabled'. Rebuild tracetools with LTTng installed "
                "(colcon build --packages-up-to tracetools --cmake-force-configure).",
}


# ------------------------------------------------------------------ reading


def _plain(v):
    """bt2 field -> plain Python value."""
    try:
        return int(v)
    except (TypeError, ValueError):
        pass
    try:
        return str(v)
    except Exception:
        return None


def read_trace_bt2(path: str):
    import bt2  # noqa: provided by python3-bt2 / python3-babeltrace
    it = bt2.TraceCollectionMessageIterator(str(path))
    for msg in it:
        if type(msg) is not bt2._EventMessageConst:
            continue
        ev = msg.event
        name = ev.name
        if not name.startswith("ros2:"):
            continue
        ctx = ev.common_context_field
        payload = ev.payload_field
        yield {"name": name[5:], "ts": msg.default_clock_snapshot.ns_from_origin,
               "pid": _plain(ctx["vpid"]) if ctx and "vpid" in ctx else 0,
               "tid": _plain(ctx["vtid"]) if ctx and "vtid" in ctx else 0,
               "procname": _plain(ctx["procname"]) if ctx and "procname" in ctx else "",
               "f": {k: _plain(payload[k]) for k in payload} if payload else {}}


BT_LINE = re.compile(r"^\[(?P<ts>[\d.]+)\].*?\sros2:(?P<name>\w+):\s*(?P<rest>.*)$")
BT_KV = re.compile(r'(\w+)\s*=\s*("(?:[^"\\]|\\.)*"|[^,}\s]+)')


def parse_babeltrace_text(lines):
    """Parse `babeltrace2 --clock-seconds` text output."""
    for line in lines:
        m = BT_LINE.match(line.strip())
        if not m:
            continue
        kv = {}
        for k, v in BT_KV.findall(m.group("rest")):
            if v.startswith('"'):
                kv[k] = v[1:-1]
            else:
                try:
                    kv[k] = int(v, 0)
                except ValueError:
                    kv[k] = v
        sec, _, frac = m.group("ts").partition(".")
        ts = int(sec) * 1_000_000_000 + int((frac + "000000000")[:9])
        ctx = {k: kv.pop(k) for k in ("vpid", "vtid", "procname", "cpu_id") if k in kv}
        yield {"name": m.group("name"), "ts": ts, "pid": ctx.get("vpid", 0), "tid": ctx.get("vtid", 0),
               "procname": ctx.get("procname", ""), "f": kv}


def read_trace_cli(path: str):
    p = subprocess.run(["babeltrace2", "--clock-seconds", str(path)], capture_output=True, text=True,
                       errors="replace")
    return list(parse_babeltrace_text(p.stdout.splitlines()))


def read_trace(path: str) -> list[dict]:
    try:
        import bt2  # noqa
        return list(read_trace_bt2(path))
    except ImportError:
        if shutil.which("babeltrace2"):
            return read_trace_cli(path)
        raise RuntimeError(INSTALL_HELP["reader"])


# ------------------------------------------------------------------ analysis


def _pct(sorted_vals, q):
    if not sorted_vals:
        return 0
    i = min(len(sorted_vals) - 1, max(0, int(round(q * (len(sorted_vals) - 1)))))
    return sorted_vals[i]


def analyze(events: list[dict], window_s: float = 30.0, max_bars: int = 60000) -> dict:
    """Turn ros2_tracing events into per-node executor/thread/callback facts and a timeline.

    Handles (pointers) are only unique inside one process, so every map is keyed by (pid, handle).
    """
    events = sorted(events, key=lambda e: e["ts"])
    nodes = {}                 # (pid, node_handle) -> {name}
    sub_topic = {}             # (pid, rcl sub handle) -> (topic, node_handle)
    rclcpp_sub = {}            # (pid, rclcpp subscription ptr) -> rcl sub handle
    timer_period = {}          # (pid, timer_handle) -> period ns
    timer_node = {}            # (pid, timer_handle) -> node_handle
    srv_info = {}              # (pid, service_handle) -> (service_name, node_handle)
    cb_owner = {}              # (pid, callback) -> dict(kind, name, node_handle, period)
    symbols = {}               # (pid, callback) -> symbol
    procnames = {}
    stacks = collections.defaultdict(list)    # (pid, tid) -> [(cb, start)]
    waits_open = {}                           # (pid, tid) -> start
    intervals = []                            # (pid, tid, cb, start, end)
    waits = []                                # (pid, tid, start, end)

    for e in events:
        n, f, pid, tid = e["name"], e["f"], e["pid"], e["tid"]
        procnames[pid] = e.get("procname") or procnames.get(pid, "")
        if n == "rcl_node_init":
            ns = f.get("namespace", "/")
            nm = f.get("node_name", "?")
            nodes[(pid, f.get("node_handle"))] = {"name": (ns.rstrip("/") + "/" + nm) if ns != "/" else "/" + nm}
        elif n == "rcl_subscription_init":
            sub_topic[(pid, f.get("subscription_handle"))] = (f.get("topic_name"), f.get("node_handle"))
        elif n == "rclcpp_subscription_init":
            rclcpp_sub[(pid, f.get("subscription"))] = f.get("subscription_handle")
        elif n == "rclcpp_subscription_callback_added":
            h = rclcpp_sub.get((pid, f.get("subscription")))
            topic, nh = sub_topic.get((pid, h), (None, None))
            cb_owner[(pid, f.get("callback"))] = {"kind": "subscription", "name": topic or "?", "node": nh}
        elif n == "rcl_timer_init":
            timer_period[(pid, f.get("timer_handle"))] = f.get("period")
        elif n == "rclcpp_timer_link_node":
            timer_node[(pid, f.get("timer_handle"))] = f.get("node_handle")
            for k, v in cb_owner.items():  # link may arrive after callback_added
                if v.get("timer") == f.get("timer_handle") and k[0] == pid:
                    v["node"] = f.get("node_handle")
        elif n == "rclcpp_timer_callback_added":
            th = f.get("timer_handle")
            period = timer_period.get((pid, th))
            cb_owner[(pid, f.get("callback"))] = {
                "kind": "timer", "timer": th, "period_ns": period, "node": timer_node.get((pid, th)),
                "name": f"timer {period / 1e6:g} ms" if period else "timer"}
        elif n == "rcl_service_init":
            srv_info[(pid, f.get("service_handle"))] = (f.get("service_name"), f.get("node_handle"))
        elif n == "rclcpp_service_callback_added":
            name, nh = srv_info.get((pid, f.get("service_handle")), ("?", None))
            cb_owner[(pid, f.get("callback"))] = {"kind": "service", "name": name, "node": nh}
        elif n == "rclcpp_callback_register":
            symbols[(pid, f.get("callback"))] = f.get("symbol")
        elif n == "callback_start":
            w = waits_open.pop((pid, tid), None)
            if w is not None:
                waits.append((pid, tid, w, e["ts"]))
            stacks[(pid, tid)].append((f.get("callback"), e["ts"]))
        elif n == "callback_end":
            st = stacks[(pid, tid)]
            cb = f.get("callback")
            for i in range(len(st) - 1, -1, -1):
                if st[i][0] == cb:
                    intervals.append((pid, tid, cb, st[i][1], e["ts"]))
                    del st[i]
                    break
        elif n == "rclcpp_executor_wait_for_work":
            waits_open[(pid, tid)] = e["ts"]
        elif n in ("rclcpp_executor_get_next_ready", "rclcpp_executor_execute"):
            w = waits_open.pop((pid, tid), None)
            if w is not None and n == "rclcpp_executor_execute":
                waits.append((pid, tid, w, e["ts"]))
            elif w is not None:
                # get_next_ready right after wait = the wait ended
                waits.append((pid, tid, w, e["ts"]))

    t_first = events[0]["ts"] if events else 0
    t_last = events[-1]["ts"] if events else 0

    # ---- callbacks
    def cb_label(pid, cb):
        o = cb_owner.get((pid, cb))
        if o:
            return o
        sym = symbols.get((pid, cb))
        return {"kind": "other", "name": (sym or f"callback {cb:#x}" if isinstance(cb, int) else str(cb)),
                "node": None}

    by_cb = collections.defaultdict(list)
    for pid, tid, cb, s, en in intervals:
        by_cb[(pid, cb)].append((s, en, tid))

    callbacks = []
    cb_index = {}
    for (pid, cb), ivs in by_cb.items():
        o = cb_label(pid, cb)
        durs = sorted((en - s) / 1000.0 for s, en, _ in ivs)
        starts = [s for s, _, _ in ivs]
        hz = (len(starts) - 1) / ((starts[-1] - starts[0]) / 1e9) if len(starts) > 1 and starts[-1] > starts[0] else 0
        node_name = nodes.get((pid, o.get("node")), {}).get("name")
        cid = len(callbacks)
        cb_index[(pid, cb)] = cid
        callbacks.append({
            "id": cid, "pid": pid, "kind": o["kind"], "name": o["name"], "node": node_name,
            "symbol": symbols.get((pid, cb)), "period_ms": (o.get("period_ns") or 0) / 1e6 or None,
            "count": len(durs), "mean_us": round(sum(durs) / len(durs), 1), "p50_us": round(_pct(durs, .5), 1),
            "p95_us": round(_pct(durs, .95), 1), "max_us": round(durs[-1], 1), "hz": round(hz, 2),
            "total_ms": round(sum(durs) / 1000.0, 2),
            "threads": sorted({t for _, _, t in ivs})})

    # ---- per process
    threads_by_pid = collections.defaultdict(set)
    for pid, tid, *_ in intervals:
        threads_by_pid[pid].add(tid)
    for pid, tid, *_ in waits:
        threads_by_pid[pid].add(tid)
    pids = sorted({k[0] for k in nodes} | set(threads_by_pid))

    processes, warnings = [], []
    span_s = max((t_last - t_first) / 1e9, 1e-9)
    for pid in pids:
        cb_threads = sorted({tid for p, tid, *_ in intervals if p == pid})
        exec_guess = ("no callbacks seen yet" if not cb_threads else
                      "single-threaded (1 thread runs callbacks)" if len(cb_threads) == 1 else
                      f"multi-threaded ({len(cb_threads)} threads run callbacks)")
        pnodes = sorted({v["name"] for k, v in nodes.items() if k[0] == pid})
        busy = {}
        for tid in cb_threads:
            busy[tid] = sum(en - s for p, t, _, s, en in intervals if p == pid and t == tid) / 1e9 / span_s
            if busy[tid] > 0.8:
                warnings.append({"level": "warn", "pid": pid,
                                 "text": f"thread {tid} of {procnames.get(pid) or pid} is busy {busy[tid]:.0%} "
                                         "of the time running callbacks; new work queues up behind it"})
        node_groups = []
        for nn in pnodes:
            node_groups.append({"node": nn, **_group_inference(
                [(t, cb, s, en) for p, t, cb, s, en in intervals if p == pid and
                 nodes.get((pid, cb_owner.get((pid, cb), {}).get("node")), {}).get("name") == nn])})
        processes.append({"pid": pid, "procname": procnames.get(pid, ""), "nodes": pnodes,
                          "executor": exec_guess, "callback_threads": cb_threads,
                          "all_threads": sorted(threads_by_pid.get(pid, [])),
                          "thread_busy": {str(k): round(v * 100, 1) for k, v in busy.items()},
                          "groups": node_groups})

    for c in callbacks:
        if c["kind"] == "timer" and c["period_ms"] and c["max_us"] / 1000.0 > c["period_ms"]:
            warnings.append({"level": "warn", "pid": c["pid"],
                             "text": f"{c['node'] or ''} {c['name']}: callback took up to {c['max_us'] / 1000:.1f} ms, "
                                     f"longer than its {c['period_ms']:g} ms period (overruns)"})
        elif c["count"] > 5 and c["max_us"] > 10 * max(c["p50_us"], 1) and c["max_us"] > 1000:
            warnings.append({"level": "info", "pid": c["pid"],
                             "text": f"{c['node'] or ''} {c['name']}: usually {c['p50_us']:.0f} us, "
                                     f"but once {c['max_us'] / 1000:.1f} ms (blocking call or contention?)"})

    # ---- timeline (last window_s seconds)
    t_cut = t_last - int(window_s * 1e9)
    rows = []
    row_of = {}
    for pid in pids:
        for tid in sorted(threads_by_pid.get(pid, [])):
            row_of[(pid, tid)] = len(rows)
            rows.append({"pid": pid, "tid": tid, "label": f"{procnames.get(pid) or pid} / {tid}"})
    bars = []
    for pid, tid, cb, s, en in intervals:
        if en >= t_cut:
            bars.append([row_of[(pid, tid)], (max(s, t_cut) - t_first) / 1e9, (en - t_first) / 1e9,
                         cb_index.get((pid, cb), -1)])
    for pid, tid, s, en in waits:
        if en >= t_cut and (pid, tid) in row_of:
            bars.append([row_of[(pid, tid)], (max(s, t_cut) - t_first) / 1e9, (en - t_first) / 1e9, -2])
    bars.sort(key=lambda b: b[1])
    if len(bars) > max_bars:
        bars = bars[-max_bars:]

    return {"events": len(events), "duration_s": round(span_s, 3) if events else 0,
            "processes": processes, "callbacks": callbacks, "warnings": warnings,
            "timeline": {"t_end": (t_last - t_first) / 1e9, "rows": rows, "bars": bars,
                         "legend": {"-2": "waiting for work (executor wait)", "-1": "unknown callback"}}}


def _group_inference(ivs: list[tuple]) -> dict:
    """Guess callback-group behaviour of one node from what actually overlapped.

    rclcpp has no tracepoint for callback groups, so this is inferred, and says so."""
    if not ivs:
        return {"groups": "unknown (no callbacks seen)", "inferred": True}
    threads = {t for t, *_ in ivs}
    ivs = sorted(ivs, key=lambda x: x[2])
    same_parallel = diff_parallel = False
    active = []
    for t, cb, s, en in ivs:
        active = [a for a in active if a[3] > s]
        for a in active:
            if a[0] != t:
                if a[1] == cb:
                    same_parallel = True
                else:
                    diff_parallel = True
        active.append((t, cb, s, en))
    if same_parallel:
        g = "Reentrant: the same callback ran on two threads at once"
    elif diff_parallel:
        g = "parallel callbacks seen: Reentrant group, or several MutuallyExclusive groups"
    elif len(threads) > 1:
        g = "callbacks moved between threads but never overlapped: one MutuallyExclusive group (default)"
    else:
        g = "one thread, no overlap: default MutuallyExclusive group (or a single-threaded executor)"
    return {"groups": g, "inferred": True, "threads": sorted(threads)}


# ------------------------------------------------------------------ session control


def _run(cmd: list[str], timeout: float = 15.0) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, errors="replace")


class TraceSession:
    def __init__(self, base_dir: Path):
        self.base_dir = Path(base_dir)
        self.name = None
        self.path: Path | None = None
        self.active = False
        self.events: list[dict] = []
        self.analysis: dict | None = None
        self.error = None
        self.lock = threading.Lock()
        self._stop = threading.Event()
        self._tracing_status = None
        self.max_events = 600_000
        threading.Thread(target=self._check_tracetools, daemon=True).start()

    # -- availability
    def _check_tracetools(self):
        if not shutil.which("ros2"):
            self._tracing_status = "unknown"
            return
        try:
            out = _run(["ros2", "run", "tracetools", "status"], timeout=20).stdout
            self._tracing_status = ("enabled" if "Tracing enabled" in out else
                                    "disabled" if "disabled" in out.lower() else "unknown")
        except Exception:
            self._tracing_status = "unknown"

    def availability(self) -> dict:
        have_lttng = bool(shutil.which("lttng"))
        try:
            import bt2  # noqa
            reader = "bt2"
        except ImportError:
            reader = "babeltrace2" if shutil.which("babeltrace2") else None
        problems = []
        if not have_lttng:
            problems.append(INSTALL_HELP["lttng"])
        if not reader:
            problems.append(INSTALL_HELP["reader"])
        if self._tracing_status == "disabled":
            problems.append(INSTALL_HELP["humble"] if os.environ.get("ROS_DISTRO") == "humble"
                            else INSTALL_HELP["disabled"])
        return {"available": have_lttng and bool(reader), "lttng": have_lttng, "reader": reader,
                "tracetools": self._tracing_status, "problems": problems}

    # -- control
    def start(self) -> dict:
        if self.active:
            return self.status()
        av = self.availability()
        if not av["available"]:
            raise RuntimeError("\n\n".join(av["problems"]))
        self.name = f"ros2gen_{time.strftime('%Y%m%d_%H%M%S')}"
        self.path = self.base_dir / self.name
        self.path.parent.mkdir(parents=True, exist_ok=True)
        steps = [
            ["lttng", "create", self.name, f"--output={self.path}"],
            ["lttng", "enable-event", "--userspace", ROS_EVENTS, f"--session={self.name}"],
            ["lttng", "add-context", "--userspace", f"--session={self.name}"] + sum((["-t", c] for c in CONTEXT), []),
            ["lttng", "start", self.name],
        ]
        for cmd in steps:
            r = _run(cmd)
            if r.returncode != 0:
                _run(["lttng", "destroy", self.name])
                raise RuntimeError(f"`{' '.join(cmd)}` failed:\n{r.stderr or r.stdout}")
        with self.lock:
            self.events, self.analysis, self.error = [], None, None
        self.active = True
        self.started = time.time()
        self._stop.clear()
        threading.Thread(target=self._rotate_loop, daemon=True).start()
        return self.status()

    def _ingest(self, chunk_path: str):
        try:
            evs = read_trace(chunk_path)
        except Exception as e:  # keep tracing, show the error
            self.error = f"could not read trace chunk: {e}"
            return
        with self.lock:
            self.events.extend(evs)
            if len(self.events) > self.max_events:
                # keep the init events (names!) and drop the oldest timing events
                keep = ("_init", "_added", "_register", "_link_node")
                init = [e for e in self.events if e["name"].endswith(keep)]
                rest = [e for e in self.events if not e["name"].endswith(keep)][-self.max_events // 2:]
                self.events = init + rest
            self.analysis = analyze(self.events)

    def _rotate_loop(self):
        rotation_ok = True
        while not self._stop.wait(2.0):
            if not rotation_ok:
                continue
            r = _run(["lttng", "rotate", self.name])
            m = re.search(r"readable at\s+(\S+)", r.stdout)
            if r.returncode != 0 or not m:
                rotation_ok = False  # old LTTng: results arrive when tracing stops
                self.error = "live view unavailable (lttng rotate failed); results appear when you stop."
                continue
            self._ingest(m.group(1).rstrip("."))

    def stop(self) -> dict:
        if not self.active:
            return self.status()
        self._stop.set()
        _run(["lttng", "stop", self.name])
        r = _run(["lttng", "rotate", self.name])
        m = re.search(r"readable at\s+(\S+)", r.stdout)
        _run(["lttng", "destroy", self.name])
        self.active = False
        if m:
            self._ingest(m.group(1).rstrip("."))
        elif not self.events and self.path:
            self._ingest(str(self.path))
        return self.status()

    def status(self) -> dict:
        return {"active": self.active, "name": self.name, "path": str(self.path) if self.path else None,
                "events": len(self.events), "error": self.error,
                "elapsed": round(time.time() - self.started, 1) if self.active else None}

    def load_events(self, events: list[dict]):
        """Used by demo mode and tests: analyze events that did not come from LTTng."""
        with self.lock:
            self.events = list(events)
            self.analysis = analyze(self.events)
