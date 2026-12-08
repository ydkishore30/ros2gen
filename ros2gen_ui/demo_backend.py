"""Demo mode: a fake robot so the dashboard can be tried (and tested) without ROS.

Graph, rates, echo, lifecycle and the recorder's pause service are simulated.
Processes started in demo mode are real (small Python programs with a few busy
threads), so the /proc thread view shows real data. The trace view analyzes
synthetic ros2_tracing events with the real analyzer."""
from __future__ import annotations

import math
import queue
import random
import sys
import threading
import time

DEMO_NODES = {
    "/camera/driver": {"pubs": {"/camera/image_raw": ("sensor_msgs/msg/Image", 30.0, 921600),
                                "/camera/camera_info": ("sensor_msgs/msg/CameraInfo", 30.0, 350)}, "subs": {}},
    "/lidar/driver": {"pubs": {"/scan": ("sensor_msgs/msg/LaserScan", 10.0, 5800)}, "subs": {}},
    "/imu_node": {"pubs": {"/imu/data": ("sensor_msgs/msg/Imu", 200.0, 320)}, "subs": {}},
    "/localization": {"pubs": {"/odom": ("nav_msgs/msg/Odometry", 50.0, 720),
                               "/tf": ("tf2_msgs/msg/TFMessage", 50.0, 150)},
                      "subs": {"/scan": None, "/imu/data": None, "/wheel/odom": None}},
    "/planner": {"pubs": {"/plan": ("nav_msgs/msg/Path", 1.0, 4000)},
                 "subs": {"/odom": None, "/goal_pose": None, "/scan": None},
                 "lifecycle": True, "actions": {"/navigate_to_pose": "nav2_msgs/action/NavigateToPose"}},
    "/controller": {"pubs": {"/cmd_vel": ("geometry_msgs/msg/Twist", 20.0, 60)},
                    "subs": {"/plan": None, "/odom": None}, "lifecycle": True},
    "/base_driver": {"pubs": {"/wheel/odom": ("nav_msgs/msg/Odometry", 50.0, 720)}, "subs": {"/cmd_vel": None}},
}
TYPES = {"/goal_pose": "geometry_msgs/msg/PoseStamped"}

LAUNCHABLES = [
    {"kind": "run", "package": "demo_robot", "name": "talker"},
    {"kind": "run", "package": "demo_robot", "name": "busy_node"},
    {"kind": "launch", "package": "demo_robot", "name": "bringup.launch.py"},
]
for i in LAUNCHABLES:
    i["id"] = f"{i['kind']}:{i['package']}:{i['name']}"

# A real process with 1 or 4 worker threads so /proc sampling has something to show.
FAKE_NODE = r'''
import threading, time, sys, math
name, nthreads = sys.argv[1], int(sys.argv[2])
print(f"[INFO] [{name}]: started (demo process, {nthreads} worker threads)", flush=True)
def work(i):
    k = 0
    while True:
        t = time.time()
        while time.time() - t < 0.004 * (i + 1):   # "callback" busy time
            math.sqrt(12345.678)
        time.sleep(0.02)                         # "waiting for work"
        k += 1
        if i == 0 and k % 50 == 0:
            print(f"[INFO] [{name}]: published {k} messages", flush=True)
for i in range(nthreads):
    threading.Thread(target=work, args=(i,), daemon=True).start()
while True:
    time.sleep(1)
'''


def fake_cmd(kind, package, name):
    nthreads = "4" if name == "busy_node" or kind == "launch" else "1"
    return [sys.executable, "-u", "-c", FAKE_NODE, f"/{name.split('.')[0]}", nthreads]


class DemoBackend:
    kind = "demo"

    def __init__(self):
        self.distro = "demo"
        self.extra_nodes: dict[str, dict] = {}
        self.lc_state = {n: "active" for n, v in DEMO_NODES.items() if v.get("lifecycle")}
        self.recorder_running = lambda: False
        self.t0 = time.time()
        self.measure_rates = True

    def shutdown(self):
        pass

    def add_process_nodes(self, name: str):
        self.extra_nodes[name] = {"pubs": {"/chatter": ("std_msgs/msg/String", 10.0, 24)}, "subs": {}}

    def remove_process_nodes(self, name: str):
        self.extra_nodes.pop(name, None)

    def _all(self):
        d = dict(DEMO_NODES)
        d.update(self.extra_nodes)
        return d

    def graph(self, max_age: float = 0.5) -> dict:
        t = time.time() - self.t0
        allnodes = self._all()
        nodes, topic_info = [], {}
        for name, spec in allnodes.items():
            if spec.get("lifecycle") and self.lc_state.get(name) in ("finalized",):
                continue
            ns, short = (name.rsplit("/", 1)[0] or "/"), name.rsplit("/", 1)[1]
            pubs = [{"name": tp, "types": [ty]} for tp, (ty, _, _) in spec["pubs"].items()]
            pubs += [{"name": "/rosout", "types": ["rcl_interfaces/msg/Log"]},
                     {"name": "/parameter_events", "types": ["rcl_interfaces/msg/ParameterEvent"]}]
            subs = []
            for tp in spec["subs"]:
                ty = TYPES.get(tp) or next((v["pubs"][tp][0] for v in allnodes.values() if tp in v["pubs"]),
                                           "std_msgs/msg/String")
                subs.append({"name": tp, "types": [ty]})
            for tp, (ty, hz, size) in spec["pubs"].items():
                topic_info[tp] = (ty, hz, size)
            services = [{"name": f"{name}/{s}", "types": [f"rcl_interfaces/srv/{t}"]}
                        for s, t in (("describe_parameters", "DescribeParameters"), ("get_parameters", "GetParameters"),
                                     ("list_parameters", "ListParameters"), ("set_parameters", "SetParameters"))]
            if spec.get("lifecycle"):
                services += [{"name": f"{name}/get_state", "types": ["lifecycle_msgs/srv/GetState"]},
                             {"name": f"{name}/change_state", "types": ["lifecycle_msgs/srv/ChangeState"]},
                             {"name": f"{name}/get_available_transitions",
                              "types": ["lifecycle_msgs/srv/GetAvailableTransitions"]}]
            acts = [{"name": a, "types": [ty]} for a, ty in spec.get("actions", {}).items()]
            nodes.append({"name": name, "short": short, "ns": ns, "hidden": False, "lifecycle": bool(spec.get("lifecycle")),
                          "pubs": pubs, "subs": subs, "services": services, "clients": [],
                          "action_servers": acts, "action_clients": []})
        if self.recorder_running():
            nodes.append({"name": "/rosbag2_recorder", "short": "rosbag2_recorder", "ns": "/", "hidden": False,
                          "lifecycle": False, "pubs": [], "subs": [{"name": tp, "types": [ty]} for tp, (ty, _, _) in topic_info.items()],
                          "services": [{"name": "/rosbag2_recorder/pause", "types": ["rosbag2_interfaces/srv/Pause"]},
                                       {"name": "/rosbag2_recorder/resume", "types": ["rosbag2_interfaces/srv/Resume"]}],
                          "clients": [], "action_servers": [], "action_clients": []})
        topics = []
        names = set(topic_info) | {s["name"] for n in nodes for s in n["subs"]} | {"/rosout", "/parameter_events"}
        for tp in sorted(names):
            ty, hz, size = topic_info.get(tp, (TYPES.get(tp, "std_msgs/msg/String"), 0.0, 0))
            if tp == "/rosout":
                ty, hz, size = "rcl_interfaces/msg/Log", 0.4, 200
            if tp == "/parameter_events":
                ty, hz, size = "rcl_interfaces/msg/ParameterEvent", 0.0, 0
            jitter = 1 + 0.02 * math.sin(t * 1.3 + len(tp)) + random.uniform(-0.01, 0.01)
            live_hz = round(hz * jitter, 2) if hz else 0.0
            if tp == "/plan" and self.lc_state.get("/planner") != "active":
                live_hz = 0.0
            if tp == "/cmd_vel" and self.lc_state.get("/controller") != "active":
                live_hz = 0.0
            topics.append({"name": tp, "types": [ty], "hidden": False, "internal": tp in ("/rosout", "/parameter_events"),
                           "pubs": [n["name"] for n in nodes if any(p["name"] == tp for p in n["pubs"])],
                           "subs": [n["name"] for n in nodes if any(p["name"] == tp for p in n["subs"])],
                           "hz": live_hz, "bw": round(live_hz * size)})
        services = []
        for n in nodes:
            for s in n["services"]:
                services.append({"name": s["name"], "types": s["types"], "hidden": False, "nodes": [n["name"]]})
        actions = [{"name": a, "types": [ty], "servers": [n], "clients": []}
                   for n, spec in allnodes.items() for a, ty in spec.get("actions", {}).items()]
        return {"backend": "demo", "distro": "demo", "time": time.time(), "nodes": nodes, "topics": topics,
                "services": sorted(services, key=lambda s: s["name"]), "actions": actions}

    # -- echo
    def echo_open(self, topic: str, max_hz: float = 10.0) -> dict:
        g = self.graph()
        t = next((x for x in g["topics"] if x["name"] == topic), None)
        if not t:
            raise KeyError(f"topic {topic} not found")
        q: queue.Queue = queue.Queue(maxsize=50)
        stop = threading.Event()

        def gen():
            i = 0
            while not stop.wait(1.0 / min(max_hz, max(t["hz"] or 2, 1))):
                i += 1
                q.put({"t": time.time(), "msg": fake_message(t["types"][0], i)})
        threading.Thread(target=gen, daemon=True).start()
        return {"queue": q, "stop": stop, "type": t["types"][0]}

    def echo_close(self, h: dict):
        h["stop"].set()

    # -- lifecycle
    TRANS = {"unconfigured": [(1, "configure"), (5, "shutdown")],
             "inactive": [(2, "cleanup"), (3, "activate"), (6, "shutdown")],
             "active": [(4, "deactivate"), (7, "shutdown")], "finalized": []}
    AFTER = {1: "inactive", 2: "unconfigured", 3: "active", 4: "inactive", 5: "finalized", 6: "finalized", 7: "finalized"}

    def lifecycle(self, node: str) -> dict:
        st = self.lc_state.get(node)
        if st is None:
            raise KeyError(f"{node} is not a lifecycle node")
        return {"node": node, "state": st, "transitions": [{"id": i, "label": l} for i, l in self.TRANS[st]]}

    def lifecycle_transition(self, node: str, transition_id: int) -> dict:
        st = self.lc_state.get(node)
        if st is None or transition_id not in [i for i, _ in self.TRANS[st]]:
            return {"success": False}
        time.sleep(0.2)
        self.lc_state[node] = self.AFTER[transition_id]
        return {"success": True}

    def find_services(self, srv_type: str) -> list[str]:
        if not self.recorder_running():
            return []
        if srv_type.endswith("Pause"):
            return ["/rosbag2_recorder/pause"]
        if srv_type.endswith("Resume"):
            return ["/rosbag2_recorder/resume"]
        return []

    def call_empty(self, srv_name: str, srv_type: str) -> bool:
        return True


def fake_message(ty: str, i: int) -> dict:
    stamp = {"sec": int(time.time()), "nanosec": int((time.time() % 1) * 1e9)}
    if ty.endswith("LaserScan"):
        return {"header": {"stamp": stamp, "frame_id": "laser"}, "angle_min": -3.14, "angle_max": 3.14,
                "range_min": 0.1, "range_max": 12.0,
                "ranges": [round(2 + math.sin(i / 5 + k / 3), 2) for k in range(16)] + ["...(720 values)"]}
    if ty.endswith("Imu"):
        return {"header": {"stamp": stamp, "frame_id": "imu"},
                "angular_velocity": {"x": 0.0, "y": 0.0, "z": round(0.1 * math.sin(i / 10), 4)},
                "linear_acceleration": {"x": round(random.gauss(0, .02), 4), "y": 0.0, "z": 9.81}}
    if ty.endswith("Odometry"):
        return {"header": {"stamp": stamp, "frame_id": "odom"}, "child_frame_id": "base_link",
                "pose": {"pose": {"position": {"x": round(i * 0.01, 3), "y": round(math.sin(i / 50), 3), "z": 0.0}}},
                "twist": {"twist": {"linear": {"x": 0.5, "y": 0.0, "z": 0.0}}}}
    if ty.endswith("Twist"):
        return {"linear": {"x": 0.5, "y": 0.0, "z": 0.0}, "angular": {"x": 0.0, "y": 0.0, "z": round(0.2 * math.sin(i / 7), 3)}}
    if ty.endswith("String"):
        return {"data": f"hello world {i}"}
    if ty.endswith("Image"):
        return {"header": {"stamp": stamp, "frame_id": "camera"}, "height": 480, "width": 640, "encoding": "rgb8",
                "data": "[921600 bytes]"}
    return {"header": {"stamp": stamp}, "seq": i}


def synthetic_trace(seconds: float = 3.0) -> list[dict]:
    """ros2_tracing-shaped events for two processes, used by demo mode and tests.

    pid 100 'localization': MultiThreadedExecutor with 2 threads, one Reentrant pair of
    subscriptions that overlap, and a 20 ms timer that sometimes overruns.
    pid 200 'controller': SingleThreadedExecutor with one timer and one subscription."""
    ev = []

    def e(ts, name, pid, tid, proc, **f):
        ev.append({"name": name, "ts": int(ts), "pid": pid, "tid": tid, "procname": proc, "f": f})

    rng = random.Random(7)
    # -- init (fires before the loop)
    e(0, "rcl_node_init", 100, 100, "localization", node_handle=0x10, rmw_handle=1, node_name="localization", namespace="/")
    e(1, "rcl_subscription_init", 100, 100, "localization", subscription_handle=0x21, node_handle=0x10,
      rmw_subscription_handle=1, topic_name="/scan", queue_depth=10)
    e(2, "rclcpp_subscription_init", 100, 100, "localization", subscription_handle=0x21, subscription=0x31)
    e(3, "rclcpp_subscription_callback_added", 100, 100, "localization", subscription=0x31, callback=0x41)
    e(4, "rcl_subscription_init", 100, 100, "localization", subscription_handle=0x22, node_handle=0x10,
      rmw_subscription_handle=2, topic_name="/imu/data", queue_depth=50)
    e(5, "rclcpp_subscription_init", 100, 100, "localization", subscription_handle=0x22, subscription=0x32)
    e(6, "rclcpp_subscription_callback_added", 100, 100, "localization", subscription=0x32, callback=0x42)
    e(7, "rcl_timer_init", 100, 100, "localization", timer_handle=0x51, period=20_000_000)
    e(8, "rclcpp_timer_callback_added", 100, 100, "localization", timer_handle=0x51, callback=0x43)
    e(9, "rclcpp_timer_link_node", 100, 100, "localization", timer_handle=0x51, node_handle=0x10)
    for cb, sym in ((0x41, "Localization::on_scan(LaserScan::SharedPtr)"), (0x42, "Localization::on_imu(Imu::SharedPtr)"),
                    (0x43, "Localization::publish_odom()")):
        e(10, "rclcpp_callback_register", 100, 100, "localization", callback=cb, symbol=sym)
    e(0, "rcl_node_init", 200, 200, "controller", node_handle=0x10, rmw_handle=1, node_name="controller", namespace="/")
    e(1, "rcl_timer_init", 200, 200, "controller", timer_handle=0x51, period=50_000_000)
    e(2, "rclcpp_timer_callback_added", 200, 200, "controller", timer_handle=0x51, callback=0x61)
    e(3, "rclcpp_timer_link_node", 200, 200, "controller", timer_handle=0x51, node_handle=0x10)
    e(4, "rcl_subscription_init", 200, 200, "controller", subscription_handle=0x21, node_handle=0x10,
      rmw_subscription_handle=1, topic_name="/odom", queue_depth=10)
    e(5, "rclcpp_subscription_init", 200, 200, "controller", subscription_handle=0x21, subscription=0x31)
    e(6, "rclcpp_subscription_callback_added", 200, 200, "controller", subscription=0x31, callback=0x62)
    e(7, "rclcpp_callback_register", 200, 200, "controller", callback=0x61, symbol="Controller::control_loop()")
    e(8, "rclcpp_callback_register", 200, 200, "controller", callback=0x62, symbol="Controller::on_odom(Odometry::SharedPtr)")

    base = 1_000_000
    end = base + seconds * 1e9
    # localization: two threads (101, 102) pick jobs from a shared queue
    jobs = []
    t = base
    while t < end:
        jobs.append((t, 0x42, rng.uniform(150e3, 400e3)))            # imu 200 Hz
        t += 5e6
    t = base
    while t < end:
        jobs.append((t, 0x41, rng.uniform(4e6, 9e6)))                 # scan 10 Hz, heavy
        jobs.append((t + 3e6, 0x41, rng.uniform(4e6, 9e6)))           # a second scan right after: overlap
        t += 100e6
    t = base
    while t < end:
        dur = rng.uniform(1e6, 3e6) if rng.random() > 0.05 else rng.uniform(22e6, 30e6)  # sometimes overruns 20 ms
        jobs.append((t, 0x43, dur))
        t += 20e6
    jobs.sort()
    free = {101: base, 102: base}
    for ready, cb, dur in jobs:
        tid = min(free, key=lambda k: free[k])
        start = max(ready, free[tid])
        if free[tid] < start:
            e(free[tid] + 1000, "rclcpp_executor_wait_for_work", 100, tid, "localization", timeout=-1)
            e(start - 2000, "rclcpp_executor_get_next_ready", 100, tid, "localization")
        e(start - 1000, "rclcpp_executor_execute", 100, tid, "localization", handle=cb)
        e(start, "callback_start", 100, tid, "localization", callback=cb, is_intra_process=0)
        e(start + dur, "callback_end", 100, tid, "localization", callback=cb)
        free[tid] = start + dur + 5000
    # controller: one thread 201
    jobs = []
    t = base
    while t < end:
        jobs.append((t, 0x61, rng.uniform(2e6, 4e6)))
        t += 50e6
    t = base + 1e6
    while t < end:
        jobs.append((t, 0x62, rng.uniform(80e3, 200e3)))
        t += 20e6
    jobs.sort()
    free_t = base
    for ready, cb, dur in jobs:
        start = max(ready, free_t)
        if free_t < start:
            e(free_t + 1000, "rclcpp_executor_wait_for_work", 200, 201, "controller", timeout=-1)
            e(start - 2000, "rclcpp_executor_get_next_ready", 200, 201, "controller")
        e(start, "callback_start", 200, 201, "controller", callback=cb, is_intra_process=0)
        e(start + dur, "callback_end", 200, 201, "controller", callback=cb)
        free_t = start + dur + 5000
    return ev
