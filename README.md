# ros2gen: never hand-edit CMakeLists.txt, package.xml or setup.py again

`ros2gen.py` is one Python file (standard library only) that creates ROS 2 packages,
nodes, messages, services, actions and launch files, and keeps the build files in
sync with what is in your package folder.

Target: ROS 2 **Humble** and **Jazzy** (guess, since the distro wasn't confirmed). Works for C++ (`ament_cmake`) and Python (`ament_python`).

## Install

```bash
sudo apt install pipx          # once, on Ubuntu
pipx install git+https://github.com/ydkishore30/ros2gen
pipx upgrade ros2gen           # get updates later
```

The repo is private, so each teammate needs read access on GitHub and git signed in
(`gh auth login`, or an SSH key with `git+ssh://git@github.com/ydkishore30/ros2gen`).

No pipx? It is one file: copy `ros2gen.py` to `~/.local/bin/ros2gen` and `chmod +x` it.

## Use it in a team (nobody has to remember anything)

Run this once in your workspace git repo:

```bash
ros2gen setup-team ~/ros2_ws      # finds src/ on its own
git add tools .githooks .github && git commit -m "Enforce ros2gen"
```

That commits three things:

| File | What it does |
|---|---|
| `tools/ros2gen.py` | a copy of the tool, so teammates install nothing |
| `.githooks/pre-commit` | on every commit, syncs all packages and stages what it fixed |
| `.github/workflows/ros2gen.yml` | GitHub fails any push or PR whose build files are out of date |

Each teammate runs one command after cloning:

```bash
python3 tools/ros2gen.py install-hook
```

From then on a teammate can just write `src/my_node.cpp` or `my_pkg/my_node.py`
and commit. The hook registers the node, adds dependencies it finds in the code,
recreates forgotten files (`setup.cfg`, `resource/<pkg>`, `__init__.py`,
`CMakeLists.txt`, `<build_type>`), and puts all of it in the same commit. If someone
skips the hook (`--no-verify`, or never ran `install-hook`), CI catches it.

To update the tool for everyone, run `ros2gen setup-team` again with the new version
and commit `tools/ros2gen.py`.

## Package creation

Two ways, pick whichever you like:

1. **Explicit:** `ros2gen new my_pkg --type cpp|python|interfaces [--nodes a b] [--deps x y]`
2. **Automatic:** just make the folder and put code in it. `sync --all`, `watch` and
   the team git hook turn any folder without a package.xml into a package:

   | You create | It becomes |
   |---|---|
   | `src/arm_control/src/arm_node.cpp` | C++ package `arm_control` with node `arm_node` |
   | `src/vision_py/vision_py/detector.py` | Python package `vision_py` with entry point `detector` (needs `def main`) |
   | `src/robot_msgs/msg/Detection.msg` | interfaces package `robot_msgs` |

   It writes `package.xml`, `CMakeLists.txt` or `setup.py`/`setup.cfg`/`resource/`/`__init__.py`,
   and the dependencies it finds in your code. Folders up to two levels deep are checked
   (`src/<pkg>` and `src/<group>/<pkg>`). Folders with a `COLCON_IGNORE` file, folders
   inside an existing package, and names that are not valid ROS names (only lowercase,
   digits, `_`) are skipped with a warning. Fill in description, maintainer and license
   in package.xml when you get a moment.

## Typical workflow

```bash
cd ~/ros2_ws/src

# 1. Interfaces package (msg / srv / action)
ros2gen new robot_interfaces --type interfaces
ros2gen add srv robot_interfaces AddTwoInts --fields "int64 a;int64 b;---;int64 sum"
ros2gen add msg robot_interfaces Status --fields "geometry_msgs/Point position;string state"
ros2gen add action robot_interfaces MoveTo

# 2. C++ package with nodes
ros2gen new robot_cpp --nodes talker
ros2gen add node robot_cpp listener --template sub
ros2gen add node robot_cpp adder_server --template service --srv robot_interfaces/AddTwoInts
ros2gen add node robot_cpp move_server --template action --action robot_interfaces/MoveTo
ros2gen add launch robot_cpp            # launch file that starts every node

# 3. Python package with nodes
ros2gen new robot_py --type python --nodes talker
ros2gen add node robot_py listener --template sub
ros2gen add dep robot_py sensor_msgs

cd .. && colcon build --symlink-install && source install/setup.bash
ros2 run robot_cpp talker
```

## Fully automatic mode

You don't even need `add`. Create a `.cpp` file with `int main(` in `src/`, or a `.py`
file with `def main(` in the Python module folder, or a `.msg` file in `msg/`, then:

```bash
ros2gen sync robot_cpp          # one package
ros2gen sync --all ~/ros2_ws/src  # every package in the workspace
ros2gen watch ~/ros2_ws/src     # keeps running, syncs the moment a file changes
```

### Dependencies are found from your code

On every `sync`/`watch`, ros2gen reads the `#include` lines (C++) and `import` lines
(Python) and adds any missing `<depend>` to package.xml:

- any interface include/import: `#include "sensor_msgs/msg/laser_scan.hpp"`, `from nav_msgs.msg import Odometry`
- common libraries: `rclcpp_action`, `tf2_ros`, `cv_bridge`, `image_transport`, `pcl_conversions`, `message_filters`, ... (list in `KNOWN_CODE_DEPS` at the top of the script; add your own there)

Things like Eigen, Boost or numpy are ignored on purpose (they are system deps,
not ROS packages). For those, `ros2gen add dep` still works.

## Commands

| Command | What it does |
|---|---|
| `new <pkg> [--type cpp\|python\|interfaces] [--nodes a b] [--deps x y]` | New package with build files ready to sync |
| `add node <pkg> <name...> [--template T] [--srv pkg/Type] [--action pkg/Type]` | Node source from a template (see table below), deps added, build files synced |
| `add msg\|srv\|action <pkg> <Name...> [--fields "a;b;---;c"]` | Interface file, rosidl setup in CMake + package.xml |
| `add dep <pkg> <dep...>` | Adds `<depend>` to package.xml, CMake picks it up |
| `add launch <pkg> [name]` | `launch/<name>.launch.py` that starts every node in the package |
| `sync [<pkg>] [--all] [--check] [--list-changed]` | Rescans, repairs missing files and rewrites the managed blocks. `--check` changes nothing and exits 1 if anything is out of date (CI) |
| `setup-team [<repo>]` | Copies the tool into the repo and adds the git hook and the GitHub check |
| `install-hook [<repo>]` | Turns on the shared git hook in a fresh clone |
| `watch [<path>] [--interval 1]` | Runs `sync` automatically on every file change |

## Node templates (`--template`)

| Template | What you get | C++ | Python |
|---|---|---|---|
| `basic` (default) | timer + publisher | yes | yes |
| `sub` | subscriber | yes | yes |
| `service` | service server (needs `--srv pkg/Type`) | yes | yes |
| `client` | service client (needs `--srv pkg/Type`) | yes | yes |
| `action` | action server with goal, cancel, feedback and result handling (needs `--action pkg/Type`) | yes | yes |
| `action_client` | action client with feedback/result callbacks (needs `--action pkg/Type`) | yes | yes |
| `params` | declared parameters + validation callback, plus `config/<node>.yaml` | yes | yes |
| `lifecycle` | managed node (configure/activate/deactivate/cleanup) | yes | yes |
| `tf_broadcaster` | publishes a transform | yes | yes |
| `tf_listener` | looks up a transform | yes | yes |
| `component` | composable node (`RCLCPP_COMPONENTS_REGISTER_NODE`), also runnable on its own | yes | no (C++ only in ROS 2) |

```bash
ros2gen add node robot_cpp camera --template component
ros2gen add node robot_cpp planner --template lifecycle
ros2gen add node robot_py goto_client --template action_client --action robot_interfaces/MoveTo
```

**Composable components are detected automatically too.** Any `src/*.cpp` that
contains `RCLCPP_COMPONENTS_REGISTER_NODE(ns::Class)` and no `main` is built as a
plugin library and registered with `rclcpp_components_register_node`, which also
creates an executable named after the file. Load it into a container with
`ros2 component load /ComponentManager robot_cpp ns::Class`, or just
`ros2 run robot_cpp camera`.

## What gets written

ros2gen only touches a clearly marked block. Everything outside it is yours.

```cmake
# >>> ros2gen managed: cmake (auto-generated, do not edit) >>>
find_package(rclcpp REQUIRED)
add_executable(talker src/talker.cpp)
ament_target_dependencies(talker rclcpp std_msgs)
install(TARGETS talker DESTINATION lib/${PROJECT_NAME})
# <<< ros2gen managed: cmake <<<
```

| Found on disk | C++ package | Python package |
|---|---|---|
| node with `main` | `add_executable`, `ament_target_dependencies`, `install(TARGETS)` | `console_scripts` entry point in setup.py |
| `src/*.cpp` with `RCLCPP_COMPONENTS_REGISTER_NODE` | plugin library + `rclcpp_components_register_node` + install | n/a |
| other `src/*.cpp` | one `<pkg>_core` shared library linked to all nodes, exported | n/a |
| `msg/ srv/ action/` | `rosidl_generate_interfaces` (with `DEPENDENCIES` read from field types), `rosidl_get_typesupport_target` when nodes are in the same package, plus `rosidl_default_generators`, `rosidl_default_runtime`, `member_of_group` and `action_msgs` in package.xml | refused, with a hint to make an `_interfaces` package |
| `launch/ config/ urdf/ rviz/ meshes/ worlds/ maps/ params/` | `install(DIRECTORY ...)` | `data_files` globs |
| `#include` / `import` of a ROS package | `<depend>` added to package.xml | `<depend>` added to package.xml |
| `<depend>` in package.xml | `find_package` + linked into every node | n/a |

**Existing packages** (for example made with `ros2 pkg create`) work too. The first
`sync` adds the block before `if(BUILD_TESTING)` / `ament_package()`, skips any
executable you already wrote by hand, and keeps hand-written `console_scripts`.

## Option B: no tool at all (`templates/CMakeLists.auto.txt`)

If you'd rather not run anything, copy `templates/CMakeLists.auto.txt` into a C++
package as `CMakeLists.txt`, change `project()`, and set
`<buildtool_depend>ament_cmake_auto</buildtool_depend>` in package.xml. It uses
`ament_cmake_auto` + `file(GLOB ... CONFIGURE_DEPENDS)` to find every node, library
source, interface and data folder each time you `colcon build`. You still add
dependencies to package.xml by hand (or with `ros2gen add dep`). Python packages have
no equivalent, so use `ros2gen sync` or `watch` for those.

## Known limits / guesses

- Tested by generating sample packages and checking the CMake with plain CMake and
  stubbed ROS functions, not yet with a real `colcon build`. Please run one
  `colcon build` and tell me if anything fails.
- Every C++ node links every `<depend>` in package.xml. Simple and safe, slightly
  more linking than needed.
- `ament_target_dependencies` is fine on Humble/Jazzy. Newer distros (Kilted, Rolling)
  deprecate it in favour of `target_link_libraries`; that needs a small switch here.
- Node names come from file names (`src/lidar_filter.cpp` gives `lidar_filter`).

## Learn more

- Creating a package: https://docs.ros.org/en/jazzy/Tutorials/Beginner-Client-Libraries/Creating-Your-First-ROS2-Package.html
- Custom msg and srv: https://docs.ros.org/en/jazzy/Tutorials/Beginner-Client-Libraries/Custom-ROS2-Interfaces.html
- Interfaces and nodes in one package: https://docs.ros.org/en/jazzy/Tutorials/Beginner-Client-Libraries/Single-Package-Define-And-Use-Interface.html
- Actions: https://docs.ros.org/en/jazzy/Tutorials/Intermediate/Creating-an-Action.html
- ament_cmake user guide: https://docs.ros.org/en/jazzy/How-To-Guides/Ament-CMake-Documentation.html
- ament_cmake_auto source: https://github.com/ament/ament_cmake/tree/rolling/ament_cmake_auto
- colcon: https://colcon.readthedocs.io/en/released/
