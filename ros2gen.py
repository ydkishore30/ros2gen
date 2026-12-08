#!/usr/bin/env python3
"""
ros2gen - stop hand-editing CMakeLists.txt, package.xml and setup.py.

How it works
------------
ros2gen owns one clearly marked block in each build file:

    # >>> ros2gen managed: cmake (auto-generated, do not edit) >>>
    ...
    # <<< ros2gen managed: cmake <<<

Every time you run `ros2gen sync` (or any `add` command, or `ros2gen watch`),
the package folder is scanned and that block is rebuilt from what is on disk:

  C++ (ament_cmake)
    src/*.cpp that contain `int main(`   -> add_executable + deps + install
    src/*.cpp without main               -> one shared library linked to all nodes
    msg/*.msg, srv/*.srv, action/*.action -> rosidl_generate_interfaces
    launch/, config/, urdf/, rviz/, ...   -> install(DIRECTORY ...)
    <depend> entries in package.xml       -> find_package + ament_target_dependencies

  Python (ament_python)
    <pkg>/<pkg>/*.py that contain `def main(`  -> console_scripts entry point
    launch/, config/, ...                       -> data_files

Everything outside the managed block is left alone, so you can still add your
own CMake below or above it.

Only the Python 3 standard library is used. Works for ROS 2 Humble and Jazzy.

Usage:  python3 ros2gen.py --help
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

VERSION = "0.4.0"

def BEGIN_(tag: str) -> str:
    return f">>> ros2gen managed: {tag} (auto-generated, do not edit) >>>"


def END_(tag: str) -> str:
    return f"<<< ros2gen managed: {tag} <<<"


BEGIN, END = BEGIN_("cmake"), END_("cmake")
EP_BEGIN, EP_END = BEGIN_("entry_points"), END_("entry_points")
DF_BEGIN, DF_END = BEGIN_("data_files"), END_("data_files")

# Dependencies that are build tools, not libraries a node links against.
NON_LINK_DEPS = {
    "ament_cmake", "ament_cmake_auto", "ament_cmake_python", "ament_python",
    "ament_lint_auto", "ament_lint_common", "ament_copyright", "ament_flake8",
    "ament_pep257", "python3-pytest", "rosidl_default_generators",
    "rosidl_default_runtime", "launch", "launch_ros", "ros2launch",
}

INSTALL_DIRS = ["launch", "config", "urdf", "rviz", "meshes", "worlds", "maps", "params"]

C_RESET, C_GREEN, C_YELLOW, C_RED, C_CYAN = "\033[0m", "\033[32m", "\033[33m", "\033[31m", "\033[36m"
if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
    C_RESET = C_GREEN = C_YELLOW = C_RED = C_CYAN = ""


def info(msg):
    if not QUIET:
        print(f"{C_GREEN}[ros2gen]{C_RESET} {msg}")
def warn(msg): print(f"{C_YELLOW}[ros2gen] warning:{C_RESET} {msg}", file=sys.stderr)
def die(msg):
    print(f"{C_RED}[ros2gen] error:{C_RESET} {msg}", file=sys.stderr)
    sys.exit(1)


# --------------------------------------------------------------------------- #
# Naming helpers
# --------------------------------------------------------------------------- #
def snake(name: str) -> str:
    s = re.sub(r"[\s\-]+", "_", name)
    s = re.sub(r"(?<=[a-z0-9])([A-Z])", r"_\1", s)
    return s.lower()


def camel(name: str) -> str:
    return "".join(p[:1].upper() + p[1:] for p in re.split(r"[_\-\s]+", name) if p)


# --check / --list-changed support: record what would change instead of writing.
CHECK_ONLY = False
QUIET = False
CHANGED: list[Path] = []


def _record(path: Path, verb: str) -> None:
    CHANGED.append(path)
    if CHECK_ONLY:
        print(f"{C_YELLOW}[ros2gen] out of date:{C_RESET} {path} ({verb})")
    elif not QUIET:
        info(f"{verb} {path}")


def write_new(path: Path, text: str, force: bool = False) -> bool:
    if path.exists() and not force:
        warn(f"{path} already exists, not overwriting (use --force)")
        return False
    if not CHECK_ONLY:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    _record(path, "created")
    return True


def write_if_changed(path: Path, text: str) -> bool:
    if path.exists() and path.read_text() == text:
        return False
    if not CHECK_ONLY:
        path.write_text(text)
    _record(path, "updated")
    return True


# --------------------------------------------------------------------------- #
# package.xml
# --------------------------------------------------------------------------- #
class PackageXml:
    def __init__(self, path: Path):
        self.path = path
        self.text = path.read_text()

    @property
    def name(self) -> str:
        m = re.search(r"<name>\s*([^<\s]+)\s*</name>", self.text)
        if not m:
            die(f"no <name> in {self.path}")
        return m.group(1)

    @property
    def build_type(self) -> str:
        m = re.search(r"<build_type>\s*([^<\s]+)\s*</build_type>", self.text)
        return m.group(1) if m else "ament_cmake"

    def deps(self, tags=("depend", "build_depend")) -> list[str]:
        out = []
        for tag in tags:
            out += re.findall(rf"<{tag}(?:\s[^>]*)?>\s*([^<\s]+)\s*</{tag}>", self.text)
        seen, uniq = set(), []
        for d in out:
            if d not in seen:
                seen.add(d)
                uniq.append(d)
        return uniq

    def has(self, tag: str, value: str) -> bool:
        return re.search(rf"<{tag}(?:\s[^>]*)?>\s*{re.escape(value)}\s*</{tag}>", self.text) is not None

    def has_any_dep(self, value: str) -> bool:
        return any(self.has(t, value) for t in
                   ("depend", "build_depend", "exec_depend", "buildtool_depend", "test_depend"))

    def add(self, tag: str, value: str) -> bool:
        if self.has(tag, value) or (tag in ("depend", "exec_depend", "build_depend") and self.has("depend", value)):
            return False
        line = f"  <{tag}>{value}</{tag}>\n"
        # Insert right after the last line of the same tag, else before <test_depend>/<export>/</package>.
        same = list(re.finditer(rf"^[ \t]*<{tag}(?:\s[^>]*)?>.*?</{tag}>[ \t]*\n", self.text, re.M))
        if same:
            pos = same[-1].end()
        else:
            m = (re.search(r"^[ \t]*<test_depend", self.text, re.M)
                 or re.search(r"^[ \t]*<export", self.text, re.M)
                 or re.search(r"^[ \t]*</package>", self.text, re.M))
            if not m:
                die(f"cannot find where to insert into {self.path}")
            pos = m.start()
        self.text = self.text[:pos] + line + self.text[pos:]
        return True

    def save(self) -> bool:
        return write_if_changed(self.path, self.text)


# --------------------------------------------------------------------------- #
# Package discovery
# --------------------------------------------------------------------------- #
def find_package(start: str | None) -> Path:
    """Find a package by path or by name inside the current workspace."""
    if start:
        p = Path(start)
        if (p / "package.xml").exists():
            return p.resolve()
        # Search by package name under ./ and ./src
        for root in (Path.cwd(), Path.cwd() / "src"):
            if not root.exists():
                continue
            for px in root.rglob("package.xml"):
                if any(part in ("build", "install", "log") for part in px.parts):
                    continue
                try:
                    if PackageXml(px).name == start:
                        return px.parent.resolve()
                except SystemExit:
                    continue
        die(f"package '{start}' not found (give a path or run inside the workspace)")
    p = Path.cwd()
    for cand in [p, *p.parents]:
        if (cand / "package.xml").exists():
            return cand
    die("not inside a ROS 2 package; pass the package name or path")


def all_packages(root: Path) -> list[Path]:
    out = []
    for px in sorted(root.rglob("package.xml")):
        if any(part in ("build", "install", "log") for part in px.relative_to(root).parts):
            continue
        if (px.parent / "COLCON_IGNORE").exists():
            continue
        out.append(px.parent)
    return out


def has_main_cpp(path: Path) -> bool:
    try:
        return re.search(r"\bint\s+main\s*\(", path.read_text(errors="ignore")) is not None
    except OSError:
        return False


def comp_class(path: Path) -> str | None:
    """Class name from RCLCPP_COMPONENTS_REGISTER_NODE(ns::Class), if any."""
    try:
        m = re.search(r"^\s*RCLCPP_COMPONENTS_REGISTER_NODE\s*\(\s*([\w:]+)\s*\)",
                      path.read_text(errors="ignore"), re.M)
    except OSError:
        return None
    return m.group(1).lstrip(":") if m else None


def has_main_py(path: Path) -> bool:
    try:
        return re.search(r"^def\s+main\s*\(", path.read_text(errors="ignore"), re.M) is not None
    except OSError:
        return False


# --------------------------------------------------------------------------- #
# Managed-block helpers
# --------------------------------------------------------------------------- #
def replace_block(text: str, block: str, comment: str, anchor_before: str | None) -> str:
    begin = f"{comment} {BEGIN}"
    end = f"{comment} {END}"
    full = f"{begin}\n{block.rstrip()}\n{end}\n"
    pat = re.compile(rf"^[ \t]*{re.escape(begin)}.*?^[ \t]*{re.escape(end)}[ \t]*\n?", re.S | re.M)
    if pat.search(text):
        return pat.sub(lambda _: full, text, count=1)
    if anchor_before:
        m = re.search(anchor_before, text, re.M)
        if m:
            return text[:m.start()] + full + "\n" + text[m.start():]
    return text.rstrip() + "\n\n" + full


def strip_block(text: str, comment: str) -> str:
    begin, end = f"{comment} {BEGIN}", f"{comment} {END}"
    return re.sub(rf"^[ \t]*{re.escape(begin)}.*?^[ \t]*{re.escape(end)}[ \t]*\n?", "", text, flags=re.S | re.M)


# --------------------------------------------------------------------------- #
# C++ sync
# --------------------------------------------------------------------------- #
def interface_files(pkg: Path) -> list[str]:
    files = []
    for sub, ext in (("msg", "msg"), ("srv", "srv"), ("action", "action")):
        d = pkg / sub
        if d.is_dir():
            files += [f"{sub}/{f.name}" for f in sorted(d.glob(f"*.{ext}"))]
    return files


def interface_deps(pkg: Path, own_name: str) -> list[str]:
    """Packages referenced by field types like `geometry_msgs/Point p`."""
    deps = set()
    for rel in interface_files(pkg):
        for line in (pkg / rel).read_text(errors="ignore").splitlines():
            line = line.split("#", 1)[0].strip()
            m = re.match(r"([A-Za-z_][\w]*)/[A-Za-z_]\w*", line)
            if m and m.group(1) != own_name:
                deps.add(m.group(1))
            if re.match(r"(builtin_interfaces/)?(Time|Duration)\b", line) and "/" not in line.split()[0]:
                pass  # bare Time/Duration are ROS1-style; ignore
    return sorted(deps)


def sync_cpp(pkg: Path, pxml: PackageXml) -> None:
    name = pxml.name
    cml_path = pkg / "CMakeLists.txt"
    if not cml_path.exists():
        die(f"{cml_path} missing")
    cml = cml_path.read_text()
    outside = strip_block(cml, "#")

    # Interfaces: make sure package.xml has what rosidl needs.
    ifaces = interface_files(pkg)
    if ifaces:
        for d in interface_deps(pkg, name):
            if not pxml.has_any_dep(d):
                pxml.add("depend", d)
        if any(f.startswith("action/") for f in ifaces):
            pxml.add("depend", "action_msgs")
        pxml.add("buildtool_depend", "rosidl_default_generators")
        pxml.add("exec_depend", "rosidl_default_runtime")
        if "rosidl_interface_packages" not in pxml.text:
            pxml.text = re.sub(r"(^[ \t]*<export>)",
                               "  <member_of_group>rosidl_interface_packages</member_of_group>\n\n\\1",
                               pxml.text, count=1, flags=re.M)
        pxml.save()

    deps = [d for d in pxml.deps() if d not in NON_LINK_DEPS and d != name]
    src = pkg / "src"
    cpp_files = sorted(src.rglob("*.cpp")) if src.is_dir() else []
    nodes = [f for f in cpp_files if has_main_cpp(f)]
    components = [(f, comp_class(f)) for f in cpp_files if f not in nodes and comp_class(f)]
    comp_files = {f for f, _ in components}
    lib_srcs = [f for f in cpp_files if f not in nodes and f not in comp_files]

    # Respect targets the user wrote by hand outside the block.
    handwritten = set(re.findall(r"add_executable\s*\(\s*([\w\-]+)", outside))
    lib_name = f"{name}_core"

    L: list[str] = []
    w = L.append
    for d in deps:
        if not re.search(rf"find_package\s*\(\s*{re.escape(d)}\b", outside):
            w(f"find_package({d} REQUIRED)")
    if deps:
        w("")

    if ifaces:
        idep = [d for d in interface_deps(pkg, name)]
        w("find_package(rosidl_default_generators REQUIRED)")
        w("rosidl_generate_interfaces(${PROJECT_NAME}")
        for f in ifaces:
            w(f'  "{f}"')
        if idep:
            w(f"  DEPENDENCIES {' '.join(idep)}")
        w(")")
        w("ament_export_dependencies(rosidl_default_runtime)")
        if nodes or lib_srcs:
            w("rosidl_get_typesupport_target(cpp_typesupport_target ${PROJECT_NAME} rosidl_typesupport_cpp)")
        w("")

    def link_block(target: str, scope: str = "") -> None:
        if deps:
            w(f"ament_target_dependencies({target}{' ' + scope if scope else ''} {' '.join(deps)})")
        if ifaces:
            w(f'target_link_libraries({target}{" " + scope if scope else ""} "${{cpp_typesupport_target}}")')

    if lib_srcs:
        w(f"add_library({lib_name} SHARED")
        for f in lib_srcs:
            w(f"  {f.relative_to(pkg).as_posix()}")
        w(")")
        w(f"target_include_directories({lib_name} PUBLIC")
        w("  $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>")
        w("  $<INSTALL_INTERFACE:include>)")
        w(f"target_compile_features({lib_name} PUBLIC cxx_std_17)")
        link_block(lib_name, "PUBLIC")
        w(f"install(TARGETS {lib_name} EXPORT export_{lib_name}")
        w("  ARCHIVE DESTINATION lib LIBRARY DESTINATION lib RUNTIME DESTINATION bin)")
        w("")

    for f, plugin in components:
        target = f"{f.stem}_component"
        if f.stem in handwritten:
            warn(f"{f.stem} already has a hand-written target, skipping the component")
            continue
        w(f"add_library({target} SHARED {f.relative_to(pkg).as_posix()})")
        w(f"target_include_directories({target} PRIVATE ${{CMAKE_CURRENT_SOURCE_DIR}}/include)")
        w(f"target_compile_features({target} PRIVATE cxx_std_17)")
        link_block(target)
        if lib_srcs:
            w(f"target_link_libraries({target} {lib_name})")
        w(f'rclcpp_components_register_node({target} PLUGIN "{plugin}" EXECUTABLE {f.stem})')
        w(f"install(TARGETS {target} ARCHIVE DESTINATION lib LIBRARY DESTINATION lib RUNTIME DESTINATION bin)")
        w("")

    exe_names = []
    for f in nodes:
        exe = f.stem
        if exe in handwritten:
            warn(f"{exe} already has a hand-written add_executable, skipping it")
            continue
        exe_names.append(exe)
        w(f"add_executable({exe} {f.relative_to(pkg).as_posix()})")
        w(f"target_include_directories({exe} PRIVATE ${{CMAKE_CURRENT_SOURCE_DIR}}/include)")
        w(f"target_compile_features({exe} PRIVATE cxx_std_17)")
        link_block(exe)
        if lib_srcs:
            w(f"target_link_libraries({exe} {lib_name})")
        w("")
    if exe_names:
        w("install(TARGETS")
        for e in exe_names:
            w(f"  {e}")
        w("  DESTINATION lib/${PROJECT_NAME})")
        w("")

    if (pkg / "include").is_dir() and "install(DIRECTORY include" not in outside:
        w("install(DIRECTORY include/ DESTINATION include)")
    dirs = [d for d in INSTALL_DIRS if (pkg / d).is_dir()]
    if dirs:
        w(f"install(DIRECTORY {' '.join(dirs)} DESTINATION share/${{PROJECT_NAME}})")
    if deps and "ament_export_dependencies(" not in outside:
        w(f"ament_export_dependencies({' '.join(deps)})")
    if lib_srcs:
        w(f"ament_export_targets(export_{lib_name} HAS_LIBRARY_TARGET)")

    block = "\n".join(L) if L else "# (nothing to register yet)"
    new = replace_block(cml, block, "#", r"^[ \t]*(if\s*\(\s*BUILD_TESTING|ament_package\s*\()")
    write_if_changed(cml_path, new)
    info(f"{name}: {len(exe_names)} node(s), {len(components)} component(s), {len(ifaces)} interface(s), "
         f"{len(lib_srcs)} library source(s), deps: {', '.join(deps) or '-'}")


# --------------------------------------------------------------------------- #
# Python sync
# --------------------------------------------------------------------------- #
def sync_python(pkg: Path, pxml: PackageXml) -> None:
    name = pxml.name
    if interface_files(pkg):
        warn(f"{name} is ament_python but has msg/srv/action files. ament_python cannot build interfaces. "
             f"Move them to a C++ package, e.g. `ros2gen new {name}_interfaces --type interfaces`.")
    setup = pkg / "setup.py"
    if not setup.exists():
        die(f"{setup} missing")
    text = setup.read_text()
    mod_dir = pkg / name
    scripts = []
    if mod_dir.is_dir():
        for f in sorted(mod_dir.rglob("*.py")):
            if f.name == "__init__.py" or not has_main_py(f):
                continue
            mod = ".".join(f.relative_to(pkg).with_suffix("").parts)
            scripts.append((f.stem, mod))

    entries = "\n".join(f"            '{exe} = {mod}:main'," for exe, mod in scripts)
    ep_block = f"            # {EP_BEGIN}\n{entries}\n            # {EP_END}" if entries else \
               f"            # {EP_BEGIN}\n            # {EP_END}"
    pat = re.compile(rf"^[ \t]*# {re.escape(EP_BEGIN)}.*?^[ \t]*# {re.escape(EP_END)}", re.S | re.M)
    if pat.search(text):
        text = pat.sub(lambda _: ep_block, text, count=1)
    else:
        m = re.search(r"(['\"]console_scripts['\"]\s*:\s*\[)(.*?)(\n?[ \t]*\])", text, re.S)
        if not m:
            die(f"could not find 'console_scripts' in {setup}. Add `entry_points={{'console_scripts': []}}` once.")
        existing = m.group(2)
        # keep hand-written entries for scripts we do not manage
        keep = [ln for ln in existing.splitlines()
                if ln.strip() and not any(re.search(rf"['\"]\s*{re.escape(e)}\s*=", ln) for e, _ in scripts)]
        body = ("\n" + "\n".join(keep) if keep else "") + "\n" + ep_block
        text = text[:m.start(2)] + body + text[m.end(2):]

    # data_files: launch/config/... (only if the file uses our glob helper)
    dirs = [d for d in INSTALL_DIRS if (pkg / d).is_dir()]
    df_lines = "\n".join(
        f"        (os.path.join('share', package_name, '{d}'), glob('{d}/*')),"
        for d in dirs)
    df_block = f"        # {DF_BEGIN}\n{df_lines}\n        # {DF_END}" if dirs else \
               f"        # {DF_BEGIN}\n        # {DF_END}"
    df_pat = re.compile(rf"(data_files\s*=\s*\[.*?)(^[ \t]*# {re.escape(DF_BEGIN)}.*?^[ \t]*# {re.escape(DF_END)})",
                        re.S | re.M)
    if df_pat.search(text):
        text = df_pat.sub(lambda m: m.group(1) + df_block, text, count=1)
    elif dirs:
        m = re.search(r"data_files\s*=\s*\[(.*?)\n([ \t]*)\]", text, re.S)
        if m:
            text = text[:m.end(1)] + "\n" + df_block + text[m.end(1):]
            if "from glob import glob" not in text:
                text = "from glob import glob\n" + text
            if not re.search(r"^import os\b", text, re.M):
                text = "import os\n" + text

    write_if_changed(setup, text)
    for d in ("launch", "launch_ros") if (pkg / "launch").is_dir() else ():
        if pxml.add("exec_depend", d):
            pxml.save()
    info(f"{name}: {len(scripts)} entry point(s): {', '.join(e for e, _ in scripts) or '-'}")


# Packages recognised from `#include "<pkg>/..."` or `import <pkg>` lines.
KNOWN_CODE_DEPS = {
    "rclcpp", "rclcpp_action", "rclcpp_components", "rclcpp_lifecycle", "rclpy",
    "tf2", "tf2_ros", "tf2_geometry_msgs", "tf2_eigen", "tf2_sensor_msgs",
    "cv_bridge", "image_transport", "pcl_conversions", "pcl_ros", "message_filters",
    "laser_geometry", "angles", "urdf", "kdl_parser", "robot_state_publisher",
    "pluginlib", "class_loader", "diagnostic_updater", "lifecycle_msgs",
    "nav2_util", "nav2_costmap_2d", "moveit_ros_planning_interface", "behaviortree_cpp",
}
CPP_IFACE_RE = re.compile(r'^\s*#\s*include\s*[<"]([a-z][a-z0-9_]*)/(?:msg|srv|action)/', re.M)
CPP_INC_RE = re.compile(r'^\s*#\s*include\s*[<"]([a-z][a-z0-9_]*)/', re.M)
PY_IFACE_RE = re.compile(r'^\s*(?:from|import)\s+([a-z][a-z0-9_]*)\.(?:msg|srv|action)\b', re.M)
PY_IMP_RE = re.compile(r'^\s*(?:from|import)\s+([a-z][a-z0-9_]*)', re.M)


def detect_code_deps(pkg: Path, pxml: PackageXml) -> None:
    """Add <depend> for packages the code uses, so nobody has to run `add dep`."""
    name = pxml.name
    found = set()
    if pxml.build_type == "ament_python":
        files = list((pkg / name).rglob("*.py")) if (pkg / name).is_dir() else []
        iface_re, inc_re = PY_IFACE_RE, PY_IMP_RE
    else:
        files = [f for d in ("src", "include") if (pkg / d).is_dir()
                 for ext in ("*.cpp", "*.hpp", "*.h", "*.cc") for f in (pkg / d).rglob(ext)]
        iface_re, inc_re = CPP_IFACE_RE, CPP_INC_RE
    for f in files:
        text = f.read_text(errors="ignore")
        found.update(iface_re.findall(text))
        found.update(d for d in inc_re.findall(text) if d in KNOWN_CODE_DEPS)
    added = [d for d in sorted(found - {name}) if not pxml.has_any_dep(d) and pxml.add("depend", d)]
    if added:
        info(f"{name}: found in code, added to package.xml: {', '.join(added)}")
        pxml.save()


def repair(pkg: Path, pxml: PackageXml) -> None:
    """Create the small files people forget, so a package always builds."""
    name = pxml.name
    if "<build_type>" not in pxml.text:
        bt = "ament_python" if (pkg / "setup.py").exists() and not (pkg / "CMakeLists.txt").exists() \
            else "ament_cmake"
        if "<export>" in pxml.text:
            pxml.text = re.sub(r"<export>", f"<export>\n    <build_type>{bt}</build_type>", pxml.text, count=1)
        else:
            pxml.text = re.sub(r"^([ \t]*)</package>",
                               f"  <export>\n    <build_type>{bt}</build_type>\n  </export>\n</package>",
                               pxml.text, count=1, flags=re.M)
        pxml.save()
    fmt = dict(name=name, description="TODO: package description", email="todo@todo.todo",
               maintainer=os.environ.get("USER", "maintainer"), license="Apache-2.0")
    if pxml.build_type == "ament_python":
        write_new(pkg / "resource" / name, "") if not (pkg / "resource" / name).exists() else None
        if not (pkg / name / "__init__.py").exists():
            write_new(pkg / name / "__init__.py", "")
        if not (pkg / "setup.cfg").exists():
            write_new(pkg / "setup.cfg", SETUP_CFG.format(name=name))
        if not (pkg / "setup.py").exists():
            write_new(pkg / "setup.py", SETUP_PY.format(df_begin=DF_BEGIN, df_end=DF_END,
                                                        ep_begin=EP_BEGIN, ep_end=EP_END, **fmt))
        if not pxml.has_any_dep("rclpy") and (pkg / name).is_dir() and any(
                "rclpy" in f.read_text(errors="ignore") for f in (pkg / name).rglob("*.py")):
            pxml.add("depend", "rclpy")
            pxml.save()
    else:
        if not (pkg / "CMakeLists.txt").exists():
            write_new(pkg / "CMakeLists.txt", CMAKE.format(name=name, begin=BEGIN, end=END))
        if not pxml.has("buildtool_depend", "ament_cmake") and pxml.build_type == "ament_cmake":
            pxml.add("buildtool_depend", "ament_cmake")
            pxml.save()


def sync(pkg: Path) -> None:
    pxml = PackageXml(pkg / "package.xml")
    repair(pkg, pxml)
    detect_code_deps(pkg, pxml)
    bt = pxml.build_type
    if bt == "ament_python":
        sync_python(pkg, pxml)
    elif bt in ("ament_cmake", "ament_cmake_auto"):
        sync_cpp(pkg, pxml)
    else:
        warn(f"{pxml.name}: build type {bt} not supported, skipped")


# --------------------------------------------------------------------------- #
# Templates
# --------------------------------------------------------------------------- #
PKG_XML = """<?xml version="1.0"?>
<?xml-model href="http://download.ros.org/schema/package_format3.xsd" schematypens="http://www.w3.org/2001/XMLSchema"?>
<package format="3">
  <name>{name}</name>
  <version>0.0.1</version>
  <description>{description}</description>
  <maintainer email="{email}">{maintainer}</maintainer>
  <license>{license}</license>

  <buildtool_depend>{buildtool}</buildtool_depend>

{deps}
  <test_depend>{test_dep}</test_depend>

  <export>
    <build_type>{build_type}</build_type>
  </export>
</package>
"""

CMAKE = """cmake_minimum_required(VERSION 3.8)
project({name})

if(CMAKE_COMPILER_IS_GNUCXX OR CMAKE_CXX_COMPILER_ID MATCHES "Clang")
  add_compile_options(-Wall -Wextra -Wpedantic)
endif()

find_package(ament_cmake REQUIRED)

# Your own CMake can go here. Do not edit inside the managed block below:
# `ros2gen sync` rewrites it from the files in src/, msg/, srv/, action/.

# {begin}
# {end}

if(BUILD_TESTING)
  find_package(ament_lint_auto REQUIRED)
  set(ament_cmake_copyright_FOUND TRUE)
  set(ament_cmake_cpplint_FOUND TRUE)
  ament_lint_auto_find_test_dependencies()
endif()

ament_package()
"""

SETUP_PY = """import os
from glob import glob
from setuptools import find_packages, setup

package_name = '{name}'

setup(
    name=package_name,
    version='0.0.1',
    packages=find_packages(exclude=['test']),
    data_files=[
        ('share/ament_index/resource_index/packages', ['resource/' + package_name]),
        ('share/' + package_name, ['package.xml']),
        # {df_begin}
        # {df_end}
    ],
    install_requires=['setuptools'],
    zip_safe=True,
    maintainer='{maintainer}',
    maintainer_email='{email}',
    description='{description}',
    license='{license}',
    tests_require=['pytest'],
    entry_points={{
        'console_scripts': [
            # {ep_begin}
            # {ep_end}
        ],
    }},
)
"""

SETUP_CFG = """[develop]
script_dir=$base/lib/{name}
[install]
install_scripts=$base/lib/{name}
"""

CPP_NODE = {
    "basic": """#include <chrono>
#include <memory>
#include <string>

#include "rclcpp/rclcpp.hpp"
#include "std_msgs/msg/string.hpp"

using namespace std::chrono_literals;

class {Class} : public rclcpp::Node
{{
public:
  {Class}()
  : Node("{node}"), count_(0)
  {{
    publisher_ = create_publisher<std_msgs::msg::String>("{node}/out", 10);
    timer_ = create_wall_timer(500ms, [this]() {{
      std_msgs::msg::String msg;
      msg.data = "hello " + std::to_string(count_++);
      RCLCPP_INFO(get_logger(), "Publishing: '%s'", msg.data.c_str());
      publisher_->publish(msg);
    }});
  }}

private:
  rclcpp::Publisher<std_msgs::msg::String>::SharedPtr publisher_;
  rclcpp::TimerBase::SharedPtr timer_;
  size_t count_;
}};

int main(int argc, char * argv[])
{{
  rclcpp::init(argc, argv);
  rclcpp::spin(std::make_shared<{Class}>());
  rclcpp::shutdown();
  return 0;
}}
""",
    "sub": """#include <memory>

#include "rclcpp/rclcpp.hpp"
#include "std_msgs/msg/string.hpp"

class {Class} : public rclcpp::Node
{{
public:
  {Class}()
  : Node("{node}")
  {{
    subscription_ = create_subscription<std_msgs::msg::String>(
      "{node}/in", 10,
      [this](const std_msgs::msg::String & msg) {{
        RCLCPP_INFO(get_logger(), "Heard: '%s'", msg.data.c_str());
      }});
  }}

private:
  rclcpp::Subscription<std_msgs::msg::String>::SharedPtr subscription_;
}};

int main(int argc, char * argv[])
{{
  rclcpp::init(argc, argv);
  rclcpp::spin(std::make_shared<{Class}>());
  rclcpp::shutdown();
  return 0;
}}
""",
    "service": """#include <memory>

#include "rclcpp/rclcpp.hpp"
#include "{srv_pkg}/srv/{srv_snake}.hpp"

using {SrvName} = {srv_pkg}::srv::{SrvName};

class {Class} : public rclcpp::Node
{{
public:
  {Class}()
  : Node("{node}")
  {{
    service_ = create_service<{SrvName}>(
      "{srv_snake}",
      [this](const std::shared_ptr<{SrvName}::Request> request,
             std::shared_ptr<{SrvName}::Response> response) {{
        (void)request;
        (void)response;
        RCLCPP_INFO(get_logger(), "Got a {SrvName} request");
        // TODO: fill in the response
      }});
  }}

private:
  rclcpp::Service<{SrvName}>::SharedPtr service_;
}};

int main(int argc, char * argv[])
{{
  rclcpp::init(argc, argv);
  rclcpp::spin(std::make_shared<{Class}>());
  rclcpp::shutdown();
  return 0;
}}
""",
    "action": """#include <functional>
#include <memory>
#include <thread>

#include "rclcpp/rclcpp.hpp"
#include "rclcpp_action/rclcpp_action.hpp"
#include "{act_pkg}/action/{act_snake}.hpp"

class {Class} : public rclcpp::Node
{{
public:
  using Action = {act_pkg}::action::{ActName};
  using GoalHandle = rclcpp_action::ServerGoalHandle<Action>;

  {Class}()
  : Node("{node}")
  {{
    server_ = rclcpp_action::create_server<Action>(
      this, "{act_snake}",
      [this](const rclcpp_action::GoalUUID &, std::shared_ptr<const Action::Goal>) {{
        RCLCPP_INFO(get_logger(), "Goal received");
        return rclcpp_action::GoalResponse::ACCEPT_AND_EXECUTE;
      }},
      [this](const std::shared_ptr<GoalHandle>) {{
        RCLCPP_INFO(get_logger(), "Cancel requested");
        return rclcpp_action::CancelResponse::ACCEPT;
      }},
      [this](const std::shared_ptr<GoalHandle> goal_handle) {{
        // Run the work in its own thread so the executor stays free.
        std::thread{{[this, goal_handle]() {{execute(goal_handle);}}}}.detach();
      }});
  }}

private:
  void execute(const std::shared_ptr<GoalHandle> goal_handle)
  {{
    auto feedback = std::make_shared<Action::Feedback>();
    auto result = std::make_shared<Action::Result>();
    rclcpp::Rate rate(1.0);
    for (int i = 0; i < 10 && rclcpp::ok(); ++i) {{
      if (goal_handle->is_canceling()) {{
        goal_handle->canceled(result);
        RCLCPP_INFO(get_logger(), "Goal canceled");
        return;
      }}
      // TODO: do one step of work and fill in feedback
      goal_handle->publish_feedback(feedback);
      rate.sleep();
    }}
    if (rclcpp::ok()) {{
      // TODO: fill in result
      goal_handle->succeed(result);
      RCLCPP_INFO(get_logger(), "Goal succeeded");
    }}
  }}

  rclcpp_action::Server<Action>::SharedPtr server_;
}};

int main(int argc, char * argv[])
{{
  rclcpp::init(argc, argv);
  rclcpp::spin(std::make_shared<{Class}>());
  rclcpp::shutdown();
  return 0;
}}
""",
}

PY_NODE = {
    "basic": """import rclpy
from rclpy.node import Node
from std_msgs.msg import String


class {Class}(Node):
    def __init__(self):
        super().__init__('{node}')
        self.publisher = self.create_publisher(String, '{node}/out', 10)
        self.count = 0
        self.timer = self.create_timer(0.5, self.on_timer)

    def on_timer(self):
        msg = String()
        msg.data = f'hello {{self.count}}'
        self.count += 1
        self.get_logger().info(f'Publishing: {{msg.data}}')
        self.publisher.publish(msg)


def main(args=None):
    rclpy.init(args=args)
    node = {Class}()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == '__main__':
    main()
""",
    "sub": """import rclpy
from rclpy.node import Node
from std_msgs.msg import String


class {Class}(Node):
    def __init__(self):
        super().__init__('{node}')
        self.subscription = self.create_subscription(String, '{node}/in', self.on_msg, 10)

    def on_msg(self, msg):
        self.get_logger().info(f'Heard: {{msg.data}}')


def main(args=None):
    rclpy.init(args=args)
    node = {Class}()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == '__main__':
    main()
""",
    "service": """import rclpy
from rclpy.node import Node
from {srv_pkg}.srv import {SrvName}


class {Class}(Node):
    def __init__(self):
        super().__init__('{node}')
        self.srv = self.create_service({SrvName}, '{srv_snake}', self.on_request)

    def on_request(self, request, response):
        self.get_logger().info('Got a {SrvName} request')
        # TODO: fill in the response
        return response


def main(args=None):
    rclpy.init(args=args)
    node = {Class}()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == '__main__':
    main()
""",
    "action": """import time

import rclpy
from rclpy.action import ActionServer, CancelResponse, GoalResponse
from rclpy.callback_groups import ReentrantCallbackGroup
from rclpy.executors import MultiThreadedExecutor
from rclpy.node import Node
from {act_pkg}.action import {ActName}


class {Class}(Node):
    def __init__(self):
        super().__init__('{node}')
        self.server = ActionServer(
            self, {ActName}, '{act_snake}',
            execute_callback=self.execute,
            goal_callback=lambda goal: GoalResponse.ACCEPT,
            cancel_callback=lambda goal_handle: CancelResponse.ACCEPT,
            callback_group=ReentrantCallbackGroup())

    def execute(self, goal_handle):
        self.get_logger().info('Executing goal')
        feedback = {ActName}.Feedback()
        for _ in range(10):
            if goal_handle.is_cancel_requested:
                goal_handle.canceled()
                self.get_logger().info('Goal canceled')
                return {ActName}.Result()
            # TODO: do one step of work and fill in feedback
            goal_handle.publish_feedback(feedback)
            time.sleep(1.0)
        goal_handle.succeed()
        result = {ActName}.Result()
        # TODO: fill in result
        return result


def main(args=None):
    rclpy.init(args=args)
    node = {Class}()
    executor = MultiThreadedExecutor()
    try:
        rclpy.spin(node, executor=executor)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == '__main__':
    main()
""",
}

# --------------------------------------------------------------------------- #
# More node templates: client, action_client, params, lifecycle, tf, component
# --------------------------------------------------------------------------- #
CPP_MAIN = """
int main(int argc, char * argv[])
{{
  rclcpp::init(argc, argv);
  rclcpp::spin(std::make_shared<{Class}>());
  rclcpp::shutdown();
  return 0;
}}
"""

CPP_NODE.update({
    "client": """#include <chrono>
#include <memory>

#include "rclcpp/rclcpp.hpp"
#include "{srv_pkg}/srv/{srv_snake}.hpp"

using namespace std::chrono_literals;
using {SrvName} = {srv_pkg}::srv::{SrvName};

class {Class} : public rclcpp::Node
{{
public:
  {Class}()
  : Node("{node}")
  {{
    client_ = create_client<{SrvName}>("{srv_snake}");
    timer_ = create_wall_timer(2s, [this]() {{send_request();}});
  }}

private:
  void send_request()
  {{
    if (!client_->service_is_ready()) {{
      RCLCPP_INFO(get_logger(), "Waiting for service '{srv_snake}'...");
      return;
    }}
    auto request = std::make_shared<{SrvName}::Request>();
    // TODO: fill in the request
    client_->async_send_request(
      request, [this](rclcpp::Client<{SrvName}>::SharedFuture future) {{
        auto response = future.get();
        (void)response;
        RCLCPP_INFO(get_logger(), "Got a response");
      }});
  }}

  rclcpp::Client<{SrvName}>::SharedPtr client_;
  rclcpp::TimerBase::SharedPtr timer_;
}};
""" + CPP_MAIN,

    "action_client": """#include <chrono>
#include <memory>

#include "rclcpp/rclcpp.hpp"
#include "rclcpp_action/rclcpp_action.hpp"
#include "{act_pkg}/action/{act_snake}.hpp"

using namespace std::chrono_literals;

class {Class} : public rclcpp::Node
{{
public:
  using Action = {act_pkg}::action::{ActName};
  using GoalHandle = rclcpp_action::ClientGoalHandle<Action>;

  {Class}()
  : Node("{node}")
  {{
    client_ = rclcpp_action::create_client<Action>(this, "{act_snake}");
    timer_ = create_wall_timer(1s, [this]() {{send_goal();}});
  }}

private:
  void send_goal()
  {{
    if (!client_->action_server_is_ready()) {{
      RCLCPP_INFO(get_logger(), "Waiting for action server '{act_snake}'...");
      return;
    }}
    timer_->cancel();  // send one goal
    Action::Goal goal;
    // TODO: fill in the goal
    rclcpp_action::Client<Action>::SendGoalOptions options;
    options.goal_response_callback = [this](const GoalHandle::SharedPtr & handle) {{
        RCLCPP_INFO(get_logger(), handle ? "Goal accepted" : "Goal rejected");
      }};
    options.feedback_callback = [this](GoalHandle::SharedPtr, const std::shared_ptr<const Action::Feedback>) {{
        RCLCPP_INFO(get_logger(), "Feedback received");
      }};
    options.result_callback = [this](const GoalHandle::WrappedResult & result) {{
        RCLCPP_INFO(
          get_logger(), "Finished: %s",
          result.code == rclcpp_action::ResultCode::SUCCEEDED ? "succeeded" : "did not succeed");
      }};
    client_->async_send_goal(goal, options);
  }}

  rclcpp_action::Client<Action>::SharedPtr client_;
  rclcpp::TimerBase::SharedPtr timer_;
}};
""" + CPP_MAIN,

    "params": """#include <chrono>
#include <memory>
#include <string>
#include <vector>

#include "rclcpp/rclcpp.hpp"

using namespace std::chrono_literals;

class {Class} : public rclcpp::Node
{{
public:
  {Class}()
  : Node("{node}")
  {{
    // Defaults here; override in config/{node}.yaml or with --ros-args -p rate_hz:=5.0
    rate_hz_ = declare_parameter<double>("rate_hz", 1.0);
    frame_id_ = declare_parameter<std::string>("frame_id", "base_link");
    enabled_ = declare_parameter<bool>("enabled", true);

    param_cb_ = add_on_set_parameters_callback(
      [this](const std::vector<rclcpp::Parameter> & params) {{
        rcl_interfaces::msg::SetParametersResult result;
        result.successful = true;
        for (const auto & p : params) {{
          if (p.get_name() == "rate_hz") {{
            if (p.as_double() <= 0.0) {{
              result.successful = false;
              result.reason = "rate_hz must be > 0";
            }} else {{
              rate_hz_ = p.as_double();
            }}
          }} else if (p.get_name() == "frame_id") {{
            frame_id_ = p.as_string();
          }} else if (p.get_name() == "enabled") {{
            enabled_ = p.as_bool();
          }}
        }}
        return result;
      }});

    timer_ = create_wall_timer(1s, [this]() {{
      if (enabled_) {{
        RCLCPP_INFO(get_logger(), "rate_hz=%.2f frame_id=%s", rate_hz_, frame_id_.c_str());
      }}
    }});
  }}

private:
  double rate_hz_;
  std::string frame_id_;
  bool enabled_;
  OnSetParametersCallbackHandle::SharedPtr param_cb_;
  rclcpp::TimerBase::SharedPtr timer_;
}};
""" + CPP_MAIN,

    "lifecycle": """#include <chrono>
#include <memory>

#include "rclcpp/rclcpp.hpp"
#include "rclcpp_lifecycle/lifecycle_node.hpp"
#include "std_msgs/msg/string.hpp"

using namespace std::chrono_literals;
using CallbackReturn = rclcpp_lifecycle::node_interfaces::LifecycleNodeInterface::CallbackReturn;

// Drive it with: ros2 lifecycle set /{node} configure   (then activate, deactivate, cleanup)
class {Class} : public rclcpp_lifecycle::LifecycleNode
{{
public:
  {Class}()
  : LifecycleNode("{node}") {{}}

  CallbackReturn on_configure(const rclcpp_lifecycle::State &) override
  {{
    publisher_ = create_publisher<std_msgs::msg::String>("{node}/out", 10);
    timer_ = create_wall_timer(1s, [this]() {{
      if (publisher_->is_activated()) {{
        std_msgs::msg::String msg;
        msg.data = "active";
        publisher_->publish(msg);
      }}
    }});
    RCLCPP_INFO(get_logger(), "configured");
    return CallbackReturn::SUCCESS;
  }}

  CallbackReturn on_activate(const rclcpp_lifecycle::State & state) override
  {{
    LifecycleNode::on_activate(state);
    RCLCPP_INFO(get_logger(), "activated");
    return CallbackReturn::SUCCESS;
  }}

  CallbackReturn on_deactivate(const rclcpp_lifecycle::State & state) override
  {{
    LifecycleNode::on_deactivate(state);
    RCLCPP_INFO(get_logger(), "deactivated");
    return CallbackReturn::SUCCESS;
  }}

  CallbackReturn on_cleanup(const rclcpp_lifecycle::State &) override
  {{
    timer_.reset();
    publisher_.reset();
    RCLCPP_INFO(get_logger(), "cleaned up");
    return CallbackReturn::SUCCESS;
  }}

  CallbackReturn on_shutdown(const rclcpp_lifecycle::State &) override
  {{
    timer_.reset();
    publisher_.reset();
    return CallbackReturn::SUCCESS;
  }}

private:
  rclcpp_lifecycle::LifecyclePublisher<std_msgs::msg::String>::SharedPtr publisher_;
  rclcpp::TimerBase::SharedPtr timer_;
}};

int main(int argc, char * argv[])
{{
  rclcpp::init(argc, argv);
  auto node = std::make_shared<{Class}>();
  rclcpp::spin(node->get_node_base_interface());
  rclcpp::shutdown();
  return 0;
}}
""",

    "tf_broadcaster": """#include <chrono>
#include <memory>

#include "geometry_msgs/msg/transform_stamped.hpp"
#include "rclcpp/rclcpp.hpp"
#if __has_include("tf2_ros/transform_broadcaster.hpp")
#include "tf2_ros/transform_broadcaster.hpp"
#else
#include "tf2_ros/transform_broadcaster.h"
#endif

using namespace std::chrono_literals;

class {Class} : public rclcpp::Node
{{
public:
  {Class}()
  : Node("{node}")
  {{
    parent_ = declare_parameter<std::string>("parent_frame", "world");
    child_ = declare_parameter<std::string>("child_frame", "base_link");
    broadcaster_ = std::make_unique<tf2_ros::TransformBroadcaster>(*this);
    timer_ = create_wall_timer(100ms, [this]() {{
      geometry_msgs::msg::TransformStamped t;
      t.header.stamp = now();
      t.header.frame_id = parent_;
      t.child_frame_id = child_;
      t.transform.rotation.w = 1.0;  // TODO: real pose
      broadcaster_->sendTransform(t);
    }});
  }}

private:
  std::string parent_, child_;
  std::unique_ptr<tf2_ros::TransformBroadcaster> broadcaster_;
  rclcpp::TimerBase::SharedPtr timer_;
}};
""" + CPP_MAIN,

    "tf_listener": """#include <chrono>
#include <memory>

#include "geometry_msgs/msg/transform_stamped.hpp"
#include "rclcpp/rclcpp.hpp"
#if __has_include("tf2_ros/buffer.hpp")
#include "tf2_ros/buffer.hpp"
#include "tf2_ros/transform_listener.hpp"
#else
#include "tf2_ros/buffer.h"
#include "tf2_ros/transform_listener.h"
#endif

using namespace std::chrono_literals;

class {Class} : public rclcpp::Node
{{
public:
  {Class}()
  : Node("{node}")
  {{
    target_ = declare_parameter<std::string>("target_frame", "world");
    source_ = declare_parameter<std::string>("source_frame", "base_link");
    buffer_ = std::make_unique<tf2_ros::Buffer>(get_clock());
    listener_ = std::make_shared<tf2_ros::TransformListener>(*buffer_);
    timer_ = create_wall_timer(1s, [this]() {{
      try {{
        auto t = buffer_->lookupTransform(target_, source_, tf2::TimePointZero);
        RCLCPP_INFO(
          get_logger(), "%s -> %s: x=%.2f y=%.2f z=%.2f", target_.c_str(), source_.c_str(),
          t.transform.translation.x, t.transform.translation.y, t.transform.translation.z);
      }} catch (const tf2::TransformException & ex) {{
        RCLCPP_WARN(get_logger(), "%s", ex.what());
      }}
    }});
  }}

private:
  std::string target_, source_;
  std::unique_ptr<tf2_ros::Buffer> buffer_;
  std::shared_ptr<tf2_ros::TransformListener> listener_;
  rclcpp::TimerBase::SharedPtr timer_;
}};
""" + CPP_MAIN,

    # Composable node: no main(). ros2gen builds it as a plugin library and also
    # generates a standalone executable with the same name as the file.
    "component": """#include <chrono>
#include <memory>

#include "rclcpp/rclcpp.hpp"
#include "rclcpp_components/register_node_macro.hpp"
#include "std_msgs/msg/string.hpp"

using namespace std::chrono_literals;

namespace {pkg}
{{

class {Class} : public rclcpp::Node
{{
public:
  explicit {Class}(const rclcpp::NodeOptions & options)
  : Node("{node}", options)
  {{
    publisher_ = create_publisher<std_msgs::msg::String>("{node}/out", 10);
    timer_ = create_wall_timer(500ms, [this]() {{
      std_msgs::msg::String msg;
      msg.data = "hello from component";
      publisher_->publish(msg);
    }});
  }}

private:
  rclcpp::Publisher<std_msgs::msg::String>::SharedPtr publisher_;
  rclcpp::TimerBase::SharedPtr timer_;
}};

}}  // namespace {pkg}

RCLCPP_COMPONENTS_REGISTER_NODE({pkg}::{Class})
""",
})

PY_MAIN = """

def main(args=None):
    rclpy.init(args=args)
    node = {Class}()
    try:
        rclpy.spin(node)
    except KeyboardInterrupt:
        pass
    finally:
        node.destroy_node()
        rclpy.try_shutdown()


if __name__ == '__main__':
    main()
"""

PY_NODE.update({
    "client": """import rclpy
from rclpy.node import Node
from {srv_pkg}.srv import {SrvName}


class {Class}(Node):
    def __init__(self):
        super().__init__('{node}')
        self.client = self.create_client({SrvName}, '{srv_snake}')
        self.timer = self.create_timer(2.0, self.send_request)

    def send_request(self):
        if not self.client.service_is_ready():
            self.get_logger().info("Waiting for service '{srv_snake}'...")
            return
        request = {SrvName}.Request()
        # TODO: fill in the request
        self.client.call_async(request).add_done_callback(self.on_response)

    def on_response(self, future):
        response = future.result()
        self.get_logger().info(f'Got a response: {{response}}')
""" + PY_MAIN,

    "action_client": """import rclpy
from rclpy.action import ActionClient
from rclpy.node import Node
from {act_pkg}.action import {ActName}


class {Class}(Node):
    def __init__(self):
        super().__init__('{node}')
        self.client = ActionClient(self, {ActName}, '{act_snake}')
        self.timer = self.create_timer(1.0, self.send_goal)

    def send_goal(self):
        if not self.client.server_is_ready():
            self.get_logger().info("Waiting for action server '{act_snake}'...")
            return
        self.timer.cancel()  # send one goal
        goal = {ActName}.Goal()
        # TODO: fill in the goal
        future = self.client.send_goal_async(goal, feedback_callback=self.on_feedback)
        future.add_done_callback(self.on_goal_response)

    def on_goal_response(self, future):
        handle = future.result()
        if not handle.accepted:
            self.get_logger().info('Goal rejected')
            return
        self.get_logger().info('Goal accepted')
        handle.get_result_async().add_done_callback(self.on_result)

    def on_feedback(self, feedback_msg):
        self.get_logger().info(f'Feedback: {{feedback_msg.feedback}}')

    def on_result(self, future):
        self.get_logger().info(f'Result: {{future.result().result}}')
""" + PY_MAIN,

    "params": """import rclpy
from rcl_interfaces.msg import SetParametersResult
from rclpy.node import Node


class {Class}(Node):
    def __init__(self):
        super().__init__('{node}')
        # Defaults here; override in config/{node}.yaml or with --ros-args -p rate_hz:=5.0
        self.declare_parameter('rate_hz', 1.0)
        self.declare_parameter('frame_id', 'base_link')
        self.declare_parameter('enabled', True)
        self.add_on_set_parameters_callback(self.on_params)
        self.timer = self.create_timer(1.0, self.on_timer)

    def on_params(self, params):
        for p in params:
            if p.name == 'rate_hz' and p.value <= 0.0:
                return SetParametersResult(successful=False, reason='rate_hz must be > 0')
        return SetParametersResult(successful=True)

    def on_timer(self):
        if self.get_parameter('enabled').value:
            self.get_logger().info(
                f"rate_hz={{self.get_parameter('rate_hz').value}} "
                f"frame_id={{self.get_parameter('frame_id').value}}")
""" + PY_MAIN,

    "lifecycle": """import rclpy
from rclpy.lifecycle import Node, State, TransitionCallbackReturn
from std_msgs.msg import String


# Drive it with: ros2 lifecycle set /{node} configure   (then activate, deactivate, cleanup)
class {Class}(Node):
    def __init__(self):
        super().__init__('{node}')
        self.publisher = None
        self.timer = None

    def on_configure(self, state: State) -> TransitionCallbackReturn:
        self.publisher = self.create_lifecycle_publisher(String, '{node}/out', 10)
        self.timer = self.create_timer(1.0, self.on_timer)
        self.get_logger().info('configured')
        return TransitionCallbackReturn.SUCCESS

    def on_activate(self, state: State) -> TransitionCallbackReturn:
        self.get_logger().info('activated')
        return super().on_activate(state)

    def on_deactivate(self, state: State) -> TransitionCallbackReturn:
        self.get_logger().info('deactivated')
        return super().on_deactivate(state)

    def on_cleanup(self, state: State) -> TransitionCallbackReturn:
        self.destroy_timer(self.timer)
        self.destroy_publisher(self.publisher)
        self.get_logger().info('cleaned up')
        return TransitionCallbackReturn.SUCCESS

    def on_shutdown(self, state: State) -> TransitionCallbackReturn:
        return TransitionCallbackReturn.SUCCESS

    def on_timer(self):
        msg = String()
        msg.data = 'active'
        self.publisher.publish(msg)  # only goes out while active
""" + PY_MAIN,

    "tf_broadcaster": """import rclpy
from geometry_msgs.msg import TransformStamped
from rclpy.node import Node
from tf2_ros import TransformBroadcaster


class {Class}(Node):
    def __init__(self):
        super().__init__('{node}')
        self.declare_parameter('parent_frame', 'world')
        self.declare_parameter('child_frame', 'base_link')
        self.broadcaster = TransformBroadcaster(self)
        self.timer = self.create_timer(0.1, self.on_timer)

    def on_timer(self):
        t = TransformStamped()
        t.header.stamp = self.get_clock().now().to_msg()
        t.header.frame_id = self.get_parameter('parent_frame').value
        t.child_frame_id = self.get_parameter('child_frame').value
        t.transform.rotation.w = 1.0  # TODO: real pose
        self.broadcaster.sendTransform(t)
""" + PY_MAIN,

    "tf_listener": """import rclpy
from rclpy.node import Node
from rclpy.time import Time
from tf2_ros import TransformException
from tf2_ros.buffer import Buffer
from tf2_ros.transform_listener import TransformListener


class {Class}(Node):
    def __init__(self):
        super().__init__('{node}')
        self.declare_parameter('target_frame', 'world')
        self.declare_parameter('source_frame', 'base_link')
        self.buffer = Buffer()
        self.listener = TransformListener(self.buffer, self)
        self.timer = self.create_timer(1.0, self.on_timer)

    def on_timer(self):
        target = self.get_parameter('target_frame').value
        source = self.get_parameter('source_frame').value
        try:
            t = self.buffer.lookup_transform(target, source, Time())
        except TransformException as ex:
            self.get_logger().warn(str(ex))
            return
        p = t.transform.translation
        self.get_logger().info(f'{{target}} -> {{source}}: x={{p.x:.2f}} y={{p.y:.2f}} z={{p.z:.2f}}')
""" + PY_MAIN,
})

PARAMS_YAML = """# Loaded by launch files: Node(..., parameters=[os.path.join(pkg_share, 'config', '{node}.yaml')])
# or: ros2 run {pkg} {node} --ros-args --params-file config/{node}.yaml
{node}:
  ros__parameters:
    rate_hz: 1.0
    frame_id: base_link
    enabled: true
"""

TEMPLATES_NEED_SRV = ("service", "client")
TEMPLATES_NEED_ACTION = ("action", "action_client")


DEFAULT_IFACE = {
    "msg": "# Example message. Edit the fields.\nstd_msgs/Header header\nstring data\n",
    "srv": "# Request\nstring command\n---\n# Response\nbool success\nstring message\n",
    "action": "# Goal\nint32 target\n---\n# Result\nbool success\n---\n# Feedback\nint32 progress\n",
}

LAUNCH_PY = """from launch import LaunchDescription
from launch_ros.actions import Node


def generate_launch_description():
    # Generated by ros2gen. Re-run `ros2gen add launch {pkg}` to regenerate.
    return LaunchDescription([
{nodes}
    ])
"""


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #
def cmd_new(a) -> None:
    root = Path(a.dir)
    pkg = root / a.name
    if (pkg / "package.xml").exists():
        die(f"{pkg} already exists")
    kind = a.type
    deps = list(a.deps or [])
    if kind == "cpp":
        deps = deps or ["rclcpp", "std_msgs"]
        buildtool, build_type, test_dep = "ament_cmake", "ament_cmake", "ament_lint_auto"
    elif kind == "python":
        deps = deps or ["rclpy", "std_msgs"]
        buildtool, build_type, test_dep = "ament_python", "ament_python", "python3-pytest"
    else:  # interfaces
        buildtool, build_type, test_dep = "ament_cmake", "ament_cmake", "ament_lint_auto"
    dep_lines = "".join(f"  <depend>{d}</depend>\n" for d in deps)
    fmt = dict(name=a.name, description=a.description, email=a.email,
               maintainer=a.maintainer, license=a.license)
    write_new(pkg / "package.xml", PKG_XML.format(buildtool=buildtool, deps=dep_lines,
                                                  test_dep=test_dep, build_type=build_type, **fmt))
    if kind in ("cpp", "interfaces"):
        write_new(pkg / "CMakeLists.txt", CMAKE.format(name=a.name, begin=BEGIN, end=END))
        if kind == "cpp":
            (pkg / "src").mkdir(parents=True, exist_ok=True)
            (pkg / "include" / a.name).mkdir(parents=True, exist_ok=True)
        else:
            (pkg / "msg").mkdir(parents=True, exist_ok=True)
            (pkg / "srv").mkdir(parents=True, exist_ok=True)
    else:
        write_new(pkg / "setup.py", SETUP_PY.format(df_begin=DF_BEGIN, df_end=DF_END,
                                                    ep_begin=EP_BEGIN, ep_end=EP_END, **fmt))
        write_new(pkg / "setup.cfg", SETUP_CFG.format(name=a.name))
        write_new(pkg / "resource" / a.name, "")
        write_new(pkg / a.name / "__init__.py", "")
        (pkg / "test").mkdir(exist_ok=True)
    for node in a.nodes or []:
        add_node(pkg, node, "basic", None)
    sync(pkg)
    info(f"package ready: {pkg}")


def add_node(pkg: Path, name: str, template: str, srv: str | None, force: bool = False,
             action: str | None = None) -> None:
    pxml = PackageXml(pkg / "package.xml")
    node = snake(name)
    ctx = dict(node=node, Class=camel(node), pkg=pxml.name)
    needs = ["std_msgs"] if template in ("basic", "sub") else []
    if template in TEMPLATES_NEED_SRV:
        if not srv:
            die(f"--srv is required with --template {template}, e.g. --srv my_interfaces/AddTwoInts")
        srv_pkg, _, srv_name = srv.rpartition("/")
        srv_pkg = srv_pkg or pxml.name
        ctx.update(srv_pkg=srv_pkg, SrvName=camel(srv_name), srv_snake=snake(srv_name))
        if srv_pkg != pxml.name:
            needs.append(srv_pkg)
    if template in TEMPLATES_NEED_ACTION:
        if not action:
            die(f"--action is required with --template {template}, e.g. --action my_interfaces/MoveTo")
        act_pkg, _, act_name = action.rpartition("/")
        act_pkg = act_pkg or pxml.name
        ctx.update(act_pkg=act_pkg, ActName=camel(act_name), act_snake=snake(act_name))
        if act_pkg != pxml.name:
            needs.append(act_pkg)
        if pxml.build_type != "ament_python":
            needs.append("rclcpp_action")
    if template == "params":
        write_new(pkg / "config" / f"{node}.yaml", PARAMS_YAML.format(**ctx), force)
    if pxml.build_type == "ament_python":
        if template not in PY_NODE:
            die(f"--template {template} is C++ only (composable components need rclcpp_components)")
        write_new(pkg / pxml.name / f"{node}.py", PY_NODE[template].format(**ctx), force)
        needs.append("rclpy")
        for d in needs:
            pxml.add("depend", d)
    else:
        write_new(pkg / "src" / f"{node}.cpp", CPP_NODE[template].format(**ctx), force)
        needs.append("rclcpp")
        for d in needs:
            pxml.add("depend", d)
    pxml.save()


def cmd_add(a) -> None:
    pkg = find_package(a.package)
    pxml = PackageXml(pkg / "package.xml")
    what = a.what
    if what == "node":
        for n in a.names:
            add_node(pkg, n, a.template, a.srv, a.force, a.action)
    elif what in ("msg", "srv", "action"):
        if pxml.build_type == "ament_python":
            die(f"{pxml.name} is a Python package and cannot hold .{what} files. "
                f"Create one with: ros2gen new {pxml.name}_interfaces --type interfaces")
        for n in a.names:
            body = DEFAULT_IFACE[what]
            if a.fields:
                parts = [p.strip() for p in a.fields.split(";")]
                body = "\n".join(parts) + "\n"
            write_new(pkg / what / f"{camel(n)}.{what}", body, a.force)
    elif what == "dep":
        for d in a.names:
            tag = "exec_depend" if pxml.build_type == "ament_python" else "depend"
            if pxml.add(tag, d):
                info(f"added <{tag}>{d}</{tag}>")
        pxml.save()
    elif what == "launch":
        pxml = PackageXml(pkg / "package.xml")
        execs = []
        if pxml.build_type == "ament_python":
            d = pkg / pxml.name
            execs = [f.stem for f in sorted(d.rglob("*.py")) if f.name != "__init__.py" and has_main_py(f)]
        else:
            execs = [f.stem for f in sorted((pkg / "src").rglob("*.cpp")) if has_main_cpp(f) or comp_class(f)]
        nodes = "\n".join(
            f"        Node(package='{pxml.name}', executable='{e}', name='{e}', output='screen'),"
            for e in execs) or "        # no nodes found yet"
        name = (a.names[0] if a.names else pxml.name)
        write_new(pkg / "launch" / f"{snake(name)}.launch.py",
                  LAUNCH_PY.format(pkg=pxml.name, nodes=nodes), force=True)
        pxml.add("exec_depend", "launch")
        pxml.add("exec_depend", "launch_ros")
        pxml.save()
    sync(pkg)


def cmd_sync(a) -> None:
    global CHECK_ONLY, QUIET
    CHECK_ONLY = a.check
    QUIET = a.list_changed
    _do_sync(a)
    if a.list_changed:
        for p in dict.fromkeys(CHANGED):
            print(p)
    if a.check:
        if CHANGED:
            print(f"{C_RED}[ros2gen] {len(set(CHANGED))} file(s) out of date. "
                  f"Run `ros2gen sync --all` and commit the result.{C_RESET}")
            sys.exit(1)
        print("[ros2gen] all build files are up to date")


SKIP_DIRS = {"build", "install", "log", ".git", "__pycache__", "tools", "docs", "test", "tests"}


def guess_kind(d: Path) -> str | None:
    """What kind of package a folder without package.xml looks like."""
    if (d / "src").is_dir() and any((d / "src").rglob("*.cpp")):
        return "cpp"
    if (d / d.name).is_dir() and any((d / d.name).glob("*.py")):
        return "python"
    if any((d / sub).is_dir() and any((d / sub).iterdir()) for sub in ("msg", "srv", "action")):
        return "interfaces"
    return None


def create_missing_packages(root: Path) -> list[Path]:
    """A folder with code but no package.xml becomes a package automatically.

    Looks at folders up to two levels below `root` (src/<pkg> or src/<group>/<pkg>)
    that are not inside, and do not contain, an existing package.
    """
    made = []
    existing = all_packages(root)

    def inside_pkg(d: Path) -> bool:
        return any(d == p or p in d.parents or d in p.parents for p in existing)

    candidates = [d for d in root.iterdir() if d.is_dir()] if root.is_dir() else []
    candidates += [g for d in list(candidates) if d.is_dir() and d.name not in SKIP_DIRS
                   for g in d.iterdir() if g.is_dir()]
    for d in candidates:
        if d.name in SKIP_DIRS or d.name.startswith(".") or (d / "COLCON_IGNORE").exists():
            continue
        if (d / "package.xml").exists() or inside_pkg(d):
            continue
        kind = guess_kind(d)
        if not kind:
            continue
        if not re.fullmatch(r"[a-z][a-z0-9_]*", d.name):
            warn(f"{d} looks like a package but '{d.name}' is not a valid ROS package name "
                 f"(lowercase letters, digits, underscores). Rename it and run sync again.")
            continue
        deps = {"cpp": ["rclcpp"], "python": ["rclpy"], "interfaces": []}[kind]
        bt = "ament_python" if kind == "python" else "ament_cmake"
        test_dep = "python3-pytest" if kind == "python" else "ament_lint_auto"
        write_new(d / "package.xml", PKG_XML.format(
            name=d.name, description="TODO: package description", email="todo@todo.todo",
            maintainer=os.environ.get("USER", "maintainer"), license="Apache-2.0",
            buildtool=bt, deps="".join(f"  <depend>{x}</depend>\n" for x in deps),
            test_dep=test_dep, build_type=bt))
        info(f"new {kind} package detected: {d.name}")
        made.append(d)
        existing.append(d)
    return made


def _do_sync(a) -> None:
    if a.all:
        root = Path(a.package or ".").resolve()
        create_missing_packages(root)
        pkgs = [p for p in all_packages(root) if (p / "package.xml").exists()]
        if not pkgs:
            die(f"no packages under {root}")
        for p in pkgs:
            sync(p)
    else:
        sync(find_package(a.package))


def snapshot(paths: list[Path]) -> dict:
    snap = {}
    for root in paths:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if d not in ("build", "install", "log", "__pycache__", ".git")]
            for f in filenames:
                if f in ("CMakeLists.txt", "setup.py"):
                    continue  # we write these ourselves
                p = Path(dirpath) / f
                try:
                    snap[p] = p.stat().st_mtime
                except OSError:
                    pass
            snap[Path(dirpath)] = len(filenames)
    return snap


def cmd_watch(a) -> None:
    root = Path(a.package or ".").resolve()
    pkgs = all_packages(root) if (a.all or not (root / "package.xml").exists()) else [root]
    if not pkgs:
        die(f"no packages under {root}")
    info(f"watching {len(pkgs)} package(s) under {root} (Ctrl+C to stop)")
    for p in pkgs:
        sync(p)
    snaps = {p: snapshot([p]) for p in pkgs}
    try:
        while True:
            time.sleep(a.interval)
            if a.all or not (root / "package.xml").exists():
                for newp in create_missing_packages(root):
                    sync(newp)
                    pkgs.append(newp)
                    snaps[newp] = snapshot([newp])
            for p in pkgs:
                s = snapshot([p])
                if s != snaps[p]:
                    info(f"change detected in {p.name}")
                    try:
                        sync(p)
                    except SystemExit:
                        pass
                    snaps[p] = snapshot([p])
    except KeyboardInterrupt:
        print()


HOOK = """#!/bin/sh
# Installed by ros2gen setup-team. Keeps CMakeLists.txt / package.xml / setup.py in sync
# on every commit and stages whatever it fixed.
root="$(git rev-parse --show-toplevel)"
changed="$(python3 "$root/tools/ros2gen.py" sync --all "$root/{src}" --list-changed)" || exit 1
if [ -n "$changed" ]; then
  echo "$changed" | while IFS= read -r f; do git add -- "$f"; done
  echo "[ros2gen] updated and staged:"
  echo "$changed" | sed 's/^/  /'
fi
"""

WORKFLOW = """name: ros2gen check
on: [push, pull_request]
jobs:
  build-files-in-sync:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - name: CMakeLists.txt, package.xml and setup.py match the code
        run: python3 tools/ros2gen.py sync --all {src} --check
"""


def git_root(path: str) -> Path:
    p = Path(path).resolve()
    for cand in [p, *p.parents]:
        if (cand / ".git").exists():
            return cand
    die(f"{p} is not inside a git repository (run `git init` first)")


def cmd_install_hook(a) -> None:
    import subprocess
    root = git_root(a.repo)
    if not (root / ".githooks" / "pre-commit").exists():
        die("no .githooks/pre-commit here; run `ros2gen setup-team` once in this repo first")
    subprocess.run(["git", "-C", str(root), "config", "core.hooksPath", ".githooks"], check=True)
    info("git hook active: build files are synced and staged on every commit")


def cmd_setup_team(a) -> None:
    import shutil
    root = git_root(a.repo)
    src = a.src if a.src is not None else ("src" if (root / "src").is_dir() else ".")
    tools = root / "tools" / "ros2gen.py"
    tools.parent.mkdir(exist_ok=True)
    if Path(__file__).resolve() != tools.resolve():
        shutil.copyfile(__file__, tools)
    tools.chmod(0o755)
    info(f"copied ros2gen to {tools} (teammates need nothing installed)")
    hook = root / ".githooks" / "pre-commit"
    hook.parent.mkdir(exist_ok=True)
    hook.write_text(HOOK.format(src=src))
    hook.chmod(0o755)
    info(f"wrote {hook}")
    wf = root / ".github" / "workflows" / "ros2gen.yml"
    wf.parent.mkdir(parents=True, exist_ok=True)
    wf.write_text(WORKFLOW.format(src=src))
    info(f"wrote {wf}")
    cmd_install_hook(argparse.Namespace(repo=str(root)))
    create_missing_packages((root / src).resolve())
    for p in all_packages((root / src).resolve()):
        sync(p)
    print(f"""
Done. Commit tools/, .githooks/ and .github/ to the repo.
Each teammate runs this once after cloning:
    python3 tools/ros2gen.py install-hook
After that, every commit fixes and stages the build files automatically,
and GitHub fails any push or pull request whose build files are out of date.""")


def cmd_ui(a) -> None:
    """Open the dashboard. The UI lives in the optional ros2gen_ui package so the
    core tool stays a single standard-library file."""
    try:
        from ros2gen_ui.app import run
    except ImportError:
        die("the dashboard is not installed. Install it with:\n"
            "  pipx install --system-site-packages 'ros2gen[ui] @ git+https://github.com/ydkishore30/ros2gen'")
    run(port=a.port, demo=a.demo, open_browser=not a.no_browser, workspace=a.workspace)


def main(argv=None) -> None:
    ap = argparse.ArgumentParser(prog="ros2gen", description=__doc__.split("\n\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--version", action="version", version=VERSION)
    sub = ap.add_subparsers(dest="cmd", required=True)

    n = sub.add_parser("new", help="create a new package")
    n.add_argument("name")
    n.add_argument("--type", choices=["cpp", "python", "interfaces"], default="cpp")
    n.add_argument("--deps", nargs="*", help="dependencies (default: rclcpp/rclpy std_msgs)")
    n.add_argument("--nodes", nargs="*", help="nodes to create right away")
    n.add_argument("--dir", default=".", help="where to create it (default: current dir)")
    n.add_argument("--description", default="TODO: package description")
    n.add_argument("--maintainer", default=os.environ.get("USER", "maintainer"))
    n.add_argument("--email", default="todo@todo.todo")
    n.add_argument("--license", default="Apache-2.0")
    n.set_defaults(func=cmd_new)

    ad = sub.add_parser("add", help="add a node, msg, srv, action, dependency or launch file")
    ad.add_argument("what", choices=["node", "msg", "srv", "action", "dep", "launch"])
    ad.add_argument("package", help="package name or path")
    ad.add_argument("names", nargs="*", help="names to add (several allowed)")
    ad.add_argument("--template", choices=list(CPP_NODE), default="basic", metavar="TEMPLATE",
                    help="node template: " + ", ".join(CPP_NODE) + " (default: basic)")
    ad.add_argument("--srv", help="service type for --template service, e.g. my_interfaces/AddTwoInts")
    ad.add_argument("--action", help="action type for --template action/action_client, e.g. my_interfaces/MoveTo")
    ad.add_argument("--fields", help='interface body, lines separated by ";", e.g. "int64 a;int64 b;---;int64 sum"')
    ad.add_argument("--force", action="store_true", help="overwrite existing files")
    ad.set_defaults(func=cmd_add)

    s = sub.add_parser("sync", help="rescan a package and rewrite the managed blocks")
    s.add_argument("package", nargs="?", help="package name/path, or workspace path with --all")
    s.add_argument("--all", action="store_true", help="sync every package under the path")
    s.add_argument("--check", action="store_true",
                   help="change nothing; exit 1 if any file is out of date (for CI)")
    s.add_argument("--list-changed", action="store_true",
                   help="print only the paths that were changed (for git hooks)")
    s.set_defaults(func=cmd_sync)

    t = sub.add_parser("setup-team", help="make a workspace repo enforce ros2gen for everyone")
    t.add_argument("repo", nargs="?", default=".", help="root of the git repo (default: .)")
    t.add_argument("--src", default=None, help="folder with the packages (default: src/ if it exists, else repo root)")
    t.set_defaults(func=cmd_setup_team)

    h = sub.add_parser("install-hook", help="turn on the shared git hook in this clone (run once after cloning)")
    h.add_argument("repo", nargs="?", default=".")
    h.set_defaults(func=cmd_install_hook)

    w = sub.add_parser("watch", help="sync automatically whenever files change")
    w.add_argument("package", nargs="?", help="package or workspace path (default: .)")
    w.add_argument("--all", action="store_true")
    w.add_argument("--interval", type=float, default=1.0)
    w.set_defaults(func=cmd_watch)

    u = sub.add_parser("ui", help="open the dashboard in your browser (needs: pip install 'ros2gen[ui]')")
    u.add_argument("--port", type=int, default=8642)
    u.add_argument("--demo", action="store_true", help="fake robot graph, no ROS needed (to try the UI)")
    u.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    u.add_argument("--workspace", default=None, help="workspace root (default: current dir)")
    u.set_defaults(func=cmd_ui)

    a = ap.parse_args(argv)
    if a.cmd == "add" and a.what not in ("launch",) and not a.names:
        die(f"give at least one name: ros2gen add {a.what} {a.package} <name>")
    a.func(a)


if __name__ == "__main__":
    main()
