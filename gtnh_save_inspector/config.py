"""User configuration (defaults for world/pid/java) stored as JSON.

Location: ``$GTNH_INSPECTOR_CONFIG`` if set, else
``%APPDATA%/gtnh-save-inspector/config.json`` on Windows,
``$XDG_CONFIG_HOME/gtnh-save-inspector/config.json`` elsewhere (falling back to ~/.config).
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from contextlib import contextmanager, nullcontext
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


def comparison_path(path) -> Path:
    """Resolve existing ancestors and compare Win32 aliases, even for new files.

    Keep the caller's original spelling for I/O. Windows preserves an explicit
    extended prefix in realpath(), including on an otherwise ordinary drive.
    """
    resolved = Path(path).resolve()
    if os.name == "nt":
        name = str(resolved)
        if name[:8].upper() == "\\\\?\\UNC\\":
            return Path("\\\\" + name[8:])
        if name.startswith("\\\\?\\") and name[5:7] == ":\\":
            return Path(name[4:])
    return resolved


def guard_output_directory(directory) -> None:
    """Do not claim a future settings file as a directory or DOS alias."""
    path = config_path()
    if path.exists():
        return
    folder, settings = comparison_path(directory), comparison_path(path)
    if settings == folder or settings in folder.parents:
        raise ValueError("cannot use the settings path as an output directory")
    if os.name != "nt":
        return
    from .core.world import validate_output_name

    try:
        validate_output_name(path)
    except ValueError as exc:
        if folder != settings.parent:
            # Check the first differing directory before mkdir. An existing
            # sibling or a simple 8.3 name cannot acquire a different alias.
            parent = next((p for p in folder.parents if p in settings.parents), None)
            if parent is None:
                return
            child = folder.relative_to(parent).parts[0]
            if (parent / child).exists() or re.fullmatch(r"[\w-]{1,8}(?:\.[\w-]{1,3})?", child, re.ASCII):
                return
        raise ValueError("ambiguous settings path %s, use a long GTNH_INSPECTOR_CONFIG "
                         "name or another output directory" % path) from exc


@contextmanager
def _settings_access(path, *, write=False):
    """Lock a stable identity, not the file replaced by an atomic save."""
    with _windows_mutex(path) if os.name == "nt" else nullcontext():
        if not write:
            yield  # POSIX readers can safely hold the old file open.
            return
        from .core.world import ensure_output_target

        # Target validation may itself open the existing file. On Windows
        # even that brief read must not conflict with another writer.
        ensure_output_target(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            yield
            return
        import fcntl

        # Atomic replace changes the file identity. Its directory is stable.
        fd = os.open(path.parent, os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            os.close(fd)


@contextmanager
def _windows_mutex(path):
    # A Windows reader can prevent a concurrent replace. Have readers use
    # the same named mutex, without creating a lock file beside user data.
    import ctypes
    import hashlib
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateMutexW.restype = wintypes.HANDLE
    kernel.CreateMutexW.argtypes = (wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR)
    # Resolving the file itself opens a handle before we own the mutex.
    # That alone can make another caller's os.replace fail on Windows.
    # Serialize on the stable directory, as with the POSIX directory lock.
    key = os.path.normcase(str(comparison_path(path.parent))).encode("utf-8", "surrogatepass")
    name = "Local\\gtnh-settings-" + hashlib.sha256(key).hexdigest()
    handle = wintypes.HANDLE(kernel.CreateMutexW(None, False, name))
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        result = kernel.WaitForSingleObject(handle, 10000)
        if result == 258:  # WAIT_TIMEOUT
            raise TimeoutError("settings are busy: %s" % path)
        if result not in (0, 128):  # WAIT_OBJECT_0 or abandoned by a dead writer
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield
        finally:
            kernel.ReleaseMutex(handle)
    finally:
        kernel.CloseHandle(handle)


def load() -> dict:
    path = config_path()
    with _settings_access(path):
        return _read(path)


def _read(path):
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


def _write(path, config):
    from .core.world import ensure_output_target

    fd, temp_path = tempfile.mkstemp(prefix="config-", suffix=".json", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(config, handle, indent=1, ensure_ascii=False, allow_nan=False)
            handle.write("\n")
        # Other programs (or an output-path check) may still briefly open
        # the file. Keep the lock, revalidate each time, and bound the wait.
        for retries_left in reversed(range(25)):
            ensure_output_target(path)
            try:
                os.replace(temp_path, path)
                break
            except OSError as exc:
                if os.name != "nt" or getattr(exc, "winerror", None) not in (5, 32) or not retries_left:
                    raise
                time.sleep(0.01)
    finally:
        if os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def save(config: dict) -> Path:
    if not isinstance(config, dict):
        raise ValueError("settings must be a JSON object")
    path = config_path()
    with _settings_access(path, write=True):
        _read(path)  # Preserve an unreadable existing file even on a full save.
        _write(path, config)
    return path


def update(values: dict) -> tuple[Path, dict]:
    """Merge CLI and GUI changes under one read-modify-write lock."""
    path = config_path()
    with _settings_access(path, write=True):
        config = _read(path)
        config.update(values)
        _write(path, config)
        return path, config


def set_value(key: str, value: str) -> Path:
    if key == "pid":
        try:
            value = int(value)
        except ValueError:
            pass
    return update({key: value})[0]


def get_value(key: str, default=None):
    return load().get(key, default)


def unset_value(key: str) -> Path:
    return unset_with_status(key)[0]


def unset_with_status(key: str) -> tuple[Path, bool]:
    """Report the mutation under the same lock that guards the update."""
    path = config_path()
    if not path.exists():
        return path, False
    with _settings_access(path, write=True):
        config = _read(path)
        if key not in config:
            return path, False
        del config[key]
        _write(path, config)
        return path, True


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
