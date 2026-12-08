"""Live ROS 2 graph through rclpy: nodes, topics, services, actions, rates,
topic echo, lifecycle transitions and small service calls (rosbag2 pause/resume).

Works on Humble and Jazzy. Imported only when rclpy is available."""
from __future__ import annotations

import collections
import os
import queue
import threading
import time

import rclpy
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy, HistoryPolicy

try:
    from rclpy.action.graph import (get_action_names_and_types,
                                    get_action_server_names_and_types_by_node,
                                    get_action_client_names_and_types_by_node)
except ImportError:  # very old rclpy
    get_action_names_and_types = None

from rosidl_runtime_py.utilities import get_message, get_service
from rosidl_runtime_py.convert import message_to_ordereddict

INTERNAL_TOPICS = {"/rosout", "/parameter_events"}
RATE_SUB_LIMIT = 300          # never open more raw subscriptions than this
RATE_WINDOW = 5.0


def full_name(name: str, ns: str) -> str:
    return (ns.rstrip("/") + "/" + name) if ns != "/" else "/" + name


def is_hidden(name: str) -> bool:
    return any(part.startswith("_") for part in name.split("/") if part)


class RateMeter:
    __slots__ = ("times", "bytes", "lock")

    def __init__(self):
        self.times = collections.deque(maxlen=2000)
        self.bytes = collections.deque(maxlen=2000)
        self.lock = threading.Lock()

    def tick(self, nbytes: int):
        with self.lock:
            self.times.append(time.monotonic())
            self.bytes.append(nbytes)

    def stats(self) -> tuple[float, float]:
        now = time.monotonic()
        with self.lock:
            while self.times and now - self.times[0] > RATE_WINDOW:
                self.times.popleft()
                self.bytes.popleft()
            n = len(self.times)
            if n < 2:
                return 0.0, 0.0
            span = self.times[-1] - self.times[0]
            period = span / (n - 1)
            if now - self.times[-1] > max(2.0, 3 * period):  # publisher went quiet
                return 0.0, 0.0
            return (n - 1) / span if span > 0 else 0.0, sum(self.bytes) / max(span, 1e-3)


class RosBackend:
    kind = "ros"

    def __init__(self):
        if not rclpy.ok():
            rclpy.init(args=None)
        self.node = Node("_ros2gen_ui", enable_rosout=False)
        self.executor = MultiThreadedExecutor(num_threads=4)
        self.executor.add_node(self.node)
        self.spin_thread = threading.Thread(target=self._spin, daemon=True)
        self.spin_thread.start()
        self.distro = os.environ.get("ROS_DISTRO", "unknown")
        self.rates: dict[str, RateMeter] = {}
        self.rate_subs: dict[str, object] = {}
        self.measure_rates = True
        self.lock = threading.Lock()
        self._graph_cache = None
        self._graph_time = 0.0

    def _spin(self):
        try:
            self.executor.spin()
        except Exception:  # shutdown races
            pass

    def shutdown(self):
        try:
            self.executor.shutdown()
            self.node.destroy_node()
            rclpy.try_shutdown() if hasattr(rclpy, "try_shutdown") else rclpy.shutdown()
        except Exception:
            pass

    # ------------------------------------------------------------ graph

    def graph(self, max_age: float = 0.5) -> dict:
        if self._graph_cache and time.time() - self._graph_time < max_age:
            return self._graph_cache
        n = self.node
        nodes = []
        for name, ns in n.get_node_names_and_namespaces():
            fn = full_name(name, ns)
            if fn == "/_ros2gen_ui":
                continue
            try:
                pubs = n.get_publisher_names_and_types_by_node(name, ns)
                subs = n.get_subscriber_names_and_types_by_node(name, ns)
                srvs = n.get_service_names_and_types_by_node(name, ns)
                clis = n.get_client_names_and_types_by_node(name, ns)
            except Exception:  # node vanished between calls
                continue
            a_srv, a_cli = [], []
            if get_action_names_and_types:
                try:
                    a_srv = get_action_server_names_and_types_by_node(n, name, ns)
                    a_cli = get_action_client_names_and_types_by_node(n, name, ns)
                except Exception:
                    pass
            srv_names = {s for s, _ in srvs}
            lifecycle = f"{fn}/get_state" in srv_names and f"{fn}/change_state" in srv_names
            nodes.append({
                "name": fn, "short": name, "ns": ns, "hidden": is_hidden(fn), "lifecycle": lifecycle,
                "pubs": [{"name": t, "types": ty} for t, ty in pubs],
                "subs": [{"name": t, "types": ty} for t, ty in subs],
                "services": [{"name": s, "types": ty} for s, ty in srvs],
                "clients": [{"name": s, "types": ty} for s, ty in clis],
                "action_servers": [{"name": a, "types": ty} for a, ty in a_srv],
                "action_clients": [{"name": a, "types": ty} for a, ty in a_cli],
            })
        topics = []
        tlist = n.get_topic_names_and_types()
        for t, types in tlist:
            topics.append({"name": t, "types": types, "hidden": is_hidden(t) or "/_action/" in t,
                           "internal": t in INTERNAL_TOPICS,
                           "pubs": [x["name"] for x in nodes if any(p["name"] == t for p in x["pubs"])],
                           "subs": [x["name"] for x in nodes if any(p["name"] == t for p in x["subs"])]})
        services = [{"name": s, "types": ty, "hidden": is_hidden(s) or "/_action/" in s,
                     "nodes": [x["name"] for x in nodes if any(p["name"] == s for p in x["services"])]}
                    for s, ty in n.get_service_names_and_types()]
        actions = []
        if get_action_names_and_types:
            for a, ty in get_action_names_and_types(n):
                actions.append({"name": a, "types": ty,
                                "servers": [x["name"] for x in nodes if any(p["name"] == a for p in x["action_servers"])],
                                "clients": [x["name"] for x in nodes if any(p["name"] == a for p in x["action_clients"])]})
        self._sync_rate_subs(tlist)
        for t in topics:
            m = self.rates.get(t["name"])
            hz, bw = m.stats() if m else (None, None)
            t["hz"] = None if hz is None else round(hz, 2)
            t["bw"] = None if bw is None else round(bw)
        g = {"backend": self.kind, "distro": self.distro, "time": time.time(),
             "nodes": nodes, "topics": topics, "services": services, "actions": actions}
        self._graph_cache, self._graph_time = g, time.time()
        return g

    # ------------------------------------------------------------ rates

    def _sync_rate_subs(self, tlist):
        if not self.measure_rates:
            return
        wanted = {}
        for t, types in tlist:
            if t == "/rosout" or not types:
                continue
            wanted[t] = types[0]
            if len(wanted) >= RATE_SUB_LIMIT:
                break
        with self.lock:
            for t in list(self.rate_subs):
                if t not in wanted:
                    self.node.destroy_subscription(self.rate_subs.pop(t))
                    self.rates.pop(t, None)
            for t, ty in wanted.items():
                if t in self.rate_subs:
                    continue
                try:
                    cls = get_message(ty)
                except Exception:
                    continue  # type not installed here: rate unknown
                meter = self.rates.setdefault(t, RateMeter())
                qos = QoSProfile(depth=5, history=HistoryPolicy.KEEP_LAST,
                                 reliability=ReliabilityPolicy.BEST_EFFORT,
                                 durability=DurabilityPolicy.VOLATILE)
                try:
                    self.rate_subs[t] = self.node.create_subscription(
                        cls, t, lambda msg, m=meter: m.tick(len(msg)), qos, raw=True)
                except Exception:
                    pass

    # ------------------------------------------------------------ echo

    def echo_open(self, topic: str, max_hz: float = 10.0) -> dict:
        types = dict(self.node.get_topic_names_and_types()).get(topic)
        if not types:
            raise KeyError(f"topic {topic} not found")
        cls = get_message(types[0])
        q: queue.Queue = queue.Queue(maxsize=50)
        last = [0.0]

        def cb(msg):
            now = time.monotonic()
            if now - last[0] < 1.0 / max_hz:
                return
            last[0] = now
            try:
                data = message_to_ordereddict(msg, truncate_length=32)
            except TypeError:
                data = message_to_ordereddict(msg)
            try:
                q.put_nowait({"t": time.time(), "msg": data})
            except queue.Full:
                pass
        qos = QoSProfile(depth=5, reliability=ReliabilityPolicy.BEST_EFFORT)
        sub = self.node.create_subscription(cls, topic, cb, qos)
        return {"queue": q, "sub": sub, "type": types[0]}

    def echo_close(self, h: dict):
        try:
            self.node.destroy_subscription(h["sub"])
        except Exception:
            pass

    # ------------------------------------------------------------ services

    def _call(self, srv_name: str, srv_type: str, request=None, timeout: float = 3.0):
        cls = get_service(srv_type)
        client = self.node.create_client(cls, srv_name)
        try:
            if not client.wait_for_service(timeout_sec=timeout):
                raise TimeoutError(f"service {srv_name} not available")
            fut = client.call_async(request if request is not None else cls.Request())
            done = threading.Event()
            fut.add_done_callback(lambda _f: done.set())
            if not done.wait(timeout):
                raise TimeoutError(f"service {srv_name} did not answer in {timeout}s")
            return fut.result()
        finally:
            self.node.destroy_client(client)

    def lifecycle(self, node: str) -> dict:
        st = self._call(f"{node}/get_state", "lifecycle_msgs/srv/GetState")
        tr = self._call(f"{node}/get_available_transitions", "lifecycle_msgs/srv/GetAvailableTransitions")
        return {"node": node, "state": st.current_state.label,
                "transitions": [{"id": t.transition.id, "label": t.transition.label} for t in tr.available_transitions]}

    def lifecycle_transition(self, node: str, transition_id: int) -> dict:
        cls = get_service("lifecycle_msgs/srv/ChangeState")
        req = cls.Request()
        req.transition.id = int(transition_id)
        res = self._call(f"{node}/change_state", "lifecycle_msgs/srv/ChangeState", req, timeout=10.0)
        return {"success": bool(res.success)}

    def find_services(self, srv_type: str) -> list[str]:
        return [s for s, ty in self.node.get_service_names_and_types() if srv_type in ty]

    def call_empty(self, srv_name: str, srv_type: str) -> bool:
        self._call(srv_name, srv_type)
        return True
