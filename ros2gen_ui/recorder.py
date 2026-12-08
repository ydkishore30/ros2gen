"""Selective recording: pick nodes and/or topics, record only those with rosbag2.

Node -> topics comes from the live ROS graph (what the node publishes and subscribes).
Pause/resume uses the recorder's ~/pause and ~/resume services (Jazzy and newer).
Humble's recorder has no pause service, so there "pause" closes the current bag and
"resume" starts the next part in the same folder (part_1, part_2, ...).
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path

from .procs import stop_group

INTERNAL = {"/rosout", "/parameter_events"}


def topics_for_nodes(graph: dict, nodes: list[str], include_subs: bool = True,
                     include_internal: bool = False) -> dict[str, list[str]]:
    """node -> topics it publishes (and subscribes to). Hidden action topics are kept:
    without them an action's feedback/status would be missing from the bag."""
    by_name = {n["name"]: n for n in graph.get("nodes", [])}
    out = {}
    for nn in nodes:
        n = by_name.get(nn)
        if not n:
            continue
        ts = [p["name"] for p in n["pubs"]]
        if include_subs:
            ts += [s["name"] for s in n["subs"]]
        ts = [t for t in ts if include_internal or t not in INTERNAL]
        out[nn] = sorted(set(ts))
    return out


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", s).strip("_") or "bag"


def dir_size(p: Path) -> int:
    total = 0
    for root, _, files in os.walk(p):
        for f in files:
            try:
                total += os.path.getsize(os.path.join(root, f))
            except OSError:
                pass
    return total


class Recorder:
    def __init__(self, backend, out_dir: Path, start_cmd=None):
        self.backend = backend
        self.out_dir = Path(out_dir)
        self.proc: subprocess.Popen | None = None
        self.folder: Path | None = None
        self.topics: list[str] = []
        self.sources: dict = {}
        self.part = 0
        self.paused = False
        self.pause_mode = None          # "service" or "split"
        self.pause_service = None
        self.before_services: set = set()
        self.started = None
        self.paused_total = 0.0
        self.paused_at = None
        self.log: list[str] = []
        self.error = None
        self.lock = threading.Lock()
        self._start_cmd = start_cmd or self._popen

    # -- process
    def _popen(self, cmd):
        return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                start_new_session=True, text=True, errors="replace")

    def _launch_part(self):
        self.part += 1
        out = self.folder / f"part_{self.part}"
        cmd = ["ros2", "bag", "record", "-o", str(out)] + self.topics
        self.before_services = set(self.backend.find_services("rosbag2_interfaces/srv/Pause"))
        self.proc = self._start_cmd(cmd)
        self.log.append("$ " + " ".join(cmd))
        if getattr(self.proc, "stdout", None):
            threading.Thread(target=self._pump, args=(self.proc,), daemon=True).start()

    def _pump(self, proc):
        for line in proc.stdout:
            self.log.append(line.rstrip())
            del self.log[:-300]

    def _recorder_service(self, kind: str) -> str | None:
        """Find our recorder's ~/pause or ~/resume (the one that appeared after we started it)."""
        t = f"rosbag2_interfaces/srv/{kind.capitalize()}"
        found = self.backend.find_services(t)
        if kind == "pause":
            new = [s for s in found if s not in self.before_services]
            found = new or found
        else:
            found = [s for s in found if s.rsplit("/", 1)[0] == (self.pause_service or "").rsplit("/", 1)[0]] or found
        return found[0] if found else None

    # -- API
    def start(self, name: str, topics: list[str], sources: dict | None = None) -> dict:
        with self.lock:
            if self.recording:
                raise RuntimeError("already recording; stop first")
            topics = sorted(set(t for t in topics if t))
            if not topics:
                raise ValueError("pick at least one node or topic")
            self.folder = self.out_dir / f"{time.strftime('%Y%m%d_%H%M%S')}_{safe_name(name or 'recording')}"
            self.folder.mkdir(parents=True, exist_ok=False)
            (self.folder / "ros2gen_selection.txt").write_text(
                "Recorded by ros2gen dashboard\n\nSources:\n" +
                "".join(f"  {k}: {', '.join(v)}\n" for k, v in (sources or {}).items()) +
                "\nTopics:\n" + "".join(f"  {t}\n" for t in topics))
            self.topics, self.sources = topics, sources or {}
            self.part, self.paused, self.paused_total, self.paused_at = 0, False, 0.0, None
            self.pause_mode, self.pause_service, self.error = None, None, None
            self.log = []
            self.started = time.time()
            self._launch_part()
            return self.status()

    @property
    def recording(self) -> bool:
        return self.proc is not None and (self.proc.poll() is None or self.paused)

    def pause(self) -> dict:
        with self.lock:
            if not self.recording or self.paused:
                return self.status()
            srv = self._recorder_service("pause")
            if srv:
                try:
                    self.backend.call_empty(srv, "rosbag2_interfaces/srv/Pause")
                    self.pause_mode, self.pause_service = "service", srv
                except Exception as e:
                    srv = None
                    self.log.append(f"[ros2gen] pause service failed ({e}); splitting instead")
            if not srv:
                stop_group(self.proc, 8.0)  # Humble: close this part cleanly
                self.pause_mode = "split"
            self.paused, self.paused_at = True, time.time()
            return self.status()

    def resume(self) -> dict:
        with self.lock:
            if not self.paused:
                return self.status()
            if self.pause_mode == "service":
                srv = self._recorder_service("resume")
                self.backend.call_empty(srv, "rosbag2_interfaces/srv/Resume")
            else:
                self._launch_part()
            self.paused_total += time.time() - (self.paused_at or time.time())
            self.paused, self.paused_at = False, None
            return self.status()

    def stop(self) -> dict:
        with self.lock:
            if self.proc is not None and self.proc.poll() is None:
                stop_group(self.proc, 10.0)
            self.paused = False
            st = self.status()
            self.proc = None
            return st

    def status(self) -> dict:
        running = self.proc is not None and self.proc.poll() is None
        dead = self.proc is not None and not running and not self.paused
        if dead and self.proc.returncode not in (0, None, -2, 130):
            self.error = f"ros2 bag exited with code {self.proc.returncode}; see log"
        elapsed = None
        if self.started and (running or self.paused):
            elapsed = time.time() - self.started - self.paused_total - \
                (time.time() - self.paused_at if self.paused and self.paused_at else 0)
        return {"recording": running or self.paused, "paused": self.paused, "pause_mode": self.pause_mode,
                "folder": str(self.folder) if self.folder else None, "part": self.part,
                "topics": self.topics, "sources": self.sources,
                "elapsed": round(elapsed, 1) if elapsed is not None else None,
                "size": dir_size(self.folder) if self.folder and self.folder.exists() else 0,
                "error": self.error, "log": self.log[-40:]}

    def list_recordings(self) -> list[dict]:
        if not self.out_dir.is_dir():
            return []
        out = []
        for d in sorted(self.out_dir.iterdir(), reverse=True):
            if not d.is_dir():
                continue
            sel = d / "ros2gen_selection.txt"
            topics = []
            if sel.exists():
                txt = sel.read_text()
                if "Topics:" in txt:
                    topics = [t.strip() for t in txt.split("Topics:", 1)[1].splitlines() if t.strip()]
            parts = sorted(p.name for p in d.iterdir() if p.is_dir())
            out.append({"name": d.name, "path": str(d), "size": dir_size(d), "parts": parts,
                        "topics": topics, "mtime": d.stat().st_mtime})
        return out[:100]
