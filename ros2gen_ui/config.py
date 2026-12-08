"""Dashboard settings in ~/.config/ros2gen/ui.json (readable only by you)."""
from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULTS = {
    "anthropic_api_key": "",
    "model": "claude-opus-5-5",
    "effort": "medium",
    "recordings_dir": str(Path.home() / "ros2gen_bags"),
    "traces_dir": str(Path.home() / ".ros" / "ros2gen_traces"),
    "measure_rates": True,
}


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "ros2gen" / "ui.json"


def load() -> dict:
    cfg = dict(DEFAULTS)
    p = config_path()
    if p.exists():
        try:
            cfg.update(json.loads(p.read_text()))
        except (OSError, ValueError):
            pass
    return cfg


def save(updates: dict) -> dict:
    cfg = load()
    for k, v in updates.items():
        if k in DEFAULTS:
            cfg[k] = v
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, p)
    os.chmod(p, 0o600)
    return cfg


def public(cfg: dict) -> dict:
    """Settings safe to send to the browser: never the key itself."""
    out = {k: v for k, v in cfg.items() if k != "anthropic_api_key"}
    key = cfg.get("anthropic_api_key") or ""
    out["has_api_key"] = bool(key)
    out["api_key_hint"] = ("…" + key[-4:]) if len(key) > 8 else ""
    out["env_api_key"] = bool(os.environ.get("ANTHROPIC_API_KEY"))
    out["config_path"] = str(config_path())
    return out
