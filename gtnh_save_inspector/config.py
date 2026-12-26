"""User configuration (defaults for world/pid/java) stored as JSON.

Location: ``$GTNH_INSPECTOR_CONFIG`` if set, else
``%APPDATA%/gtnh-save-inspector/config.json`` on Windows,
``$XDG_CONFIG_HOME/gtnh-save-inspector/config.json`` elsewhere (falling back to ~/.config).
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
from pathlib import Path

CONFIG_KEYS = ("world", "saves", "pid", "java", "profile",
               "snapshot_dir", "csv_dir", "language", "theme")


def config_path() -> Path:
    # Environment paths have always been literal (even a leading "~").
    # Anchor them before CLI/GUI path comparisons can expand that component.
    override = os.environ.get("GTNH_INSPECTOR_CONFIG")
    if override:
        return Path(override).absolute()
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home())
    else:
        base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base).absolute() / "gtnh-save-inspector" / "config.json"


def workspace_path() -> Path:
    return config_path().absolute().parent / "gui-workspace"


def load() -> dict:
    path = config_path()
    try:
        with path.open("r", encoding="utf-8-sig") as handle:
            payload = json.load(handle)
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise ValueError("cannot read settings %s: %s" % (path, exc)) from exc
    if not isinstance(payload, dict):
        raise ValueError("invalid settings %s: expected a JSON object" % path)
    try:
        json.dumps(payload, allow_nan=False)
    except ValueError as exc:
        raise ValueError("invalid settings %s: %s" % (path, exc)) from exc
    return payload


_save_lock = threading.Lock()
_value_lock = threading.Lock()


def save(config: dict) -> Path:
    from .core.world import ensure_output_target

    path = config_path()
    ensure_output_target(path)
    if not isinstance(config, dict):
        raise ValueError("settings must be a JSON object")
    path.parent.mkdir(parents=True, exist_ok=True)
    with _save_lock:
        if path.exists():
            load()  # A direct GUI save must also preserve an unreadable file.
        fd, temp_path = tempfile.mkstemp(prefix="config-", suffix=".json", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(config, handle, indent=1, ensure_ascii=False, allow_nan=False)
                handle.write("\n")
            ensure_output_target(path)
            os.replace(temp_path, path)
        finally:
            if os.path.exists(temp_path):
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
    return path


def set_value(key: str, value: str) -> Path:
    with _value_lock:
        config = load()
        if key == "pid":
            try:
                config[key] = int(value)
            except ValueError:
                config[key] = value
        else:
            config[key] = value
        return save(config)


def get_value(key: str, default=None):
    return load().get(key, default)


def unset_value(key: str) -> Path:
    return unset_with_status(key)[0]


def unset_with_status(key: str) -> tuple[Path, bool]:
    """Report the mutation under the same lock that guards the update."""
    with _value_lock:
        config = load()
        if key not in config:
            return config_path(), False
        del config[key]
        return save(config), True


def apply_defaults(args) -> None:
    """Fill unset CLI arguments from the config file (mutates argparse Namespace)."""
    if not any(hasattr(args, key) and getattr(args, key) is None
               for key in ("world", "dir", "java", "profile", "pid")):
        return
    config = load()
    # Validate only settings that are actually inherited. An explicit CLI
    # value must override a bad saved value, including --profile auto.
    for name, key in (("world", "world"), ("dir", "saves"), ("java", "java"), ("profile", "profile")):
        if not hasattr(args, name) or getattr(args, name) is not None:
            continue
        value = config.get(key)
        if value is None or value == "":
            # The GUI saves empty strings to clear defaults.
            continue
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError("invalid saved setting %r, expected a non-empty string" % key)
        setattr(args, name, value.strip() if name == "profile" else value)
    if hasattr(args, "pid") and getattr(args, "pid", None) is None:
        pid = config.get("pid")
        if isinstance(pid, str) and pid.lower() == "auto":
            args.pid = "auto"
        elif type(pid) is int or (isinstance(pid, str) and pid.isdecimal()):
            args.pid = int(pid)
        elif pid is not None and pid != "":
            raise ValueError("invalid saved setting 'pid', expected a process id or auto")
