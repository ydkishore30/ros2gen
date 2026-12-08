import argparse

from .app import run


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m ros2gen_ui", description="ros2gen dashboard")
    ap.add_argument("--port", type=int, default=8642)
    ap.add_argument("--demo", action="store_true", help="fake robot graph, no ROS needed")
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--workspace", default=None)
    a = ap.parse_args(argv)
    run(port=a.port, demo=a.demo, open_browser=not a.no_browser, workspace=a.workspace)


if __name__ == "__main__":
    main()
