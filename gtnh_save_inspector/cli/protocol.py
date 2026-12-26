"""CLI wire formats, output path validation and atomic test reports."""

from __future__ import annotations

import json
import math
import os
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path

from .. import __version__
from ..config import config_path
from ..core.snapshot import JS_SAFE_INTEGER, now_iso
from ..core.world import ensure_output_target, validate_output_name

REPORT_FORMAT = 1
EXIT_CODES = {"PASS": 0, "FAIL": 1, "ERROR": 2, "INCONCLUSIVE": 3}


def configure_stdio():
    """Pipes on Windows otherwise inherit the system code page."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def _safe_payload(args, payload):
    """Prepare a JSON value without changing data kept for exact comparisons."""
    safe_ints = getattr(args, "safe_integers", False)
    annotate = (safe_ints and isinstance(payload, dict) and "entries" in payload
                and "snapshot" in payload and "format" in payload)
    integer_paths = []

    def convert(value, path=None):
        if isinstance(value, int) and safe_ints and abs(value) > JS_SAFE_INTEGER:
            if path and path[0] in ("snapshot", "entries"):
                integer_paths.append(path)
            return str(value)
        if isinstance(value, float) and not math.isfinite(value):
            return None
        if isinstance(value, (tuple, list)):
            return [convert(item, path + [i] if path is not None else None)
                    for i, item in enumerate(value)]
        if isinstance(value, dict):
            return {key: convert(item, path + [key] if path is not None else None)
                    for key, item in value.items()}
        return value

    result = convert(payload, [] if annotate else None)
    if integer_paths:
        result["integer_paths"] = integer_paths
    return result


def _json_text(args, payload):
    compact = getattr(args, "compact_json", False) or getattr(args, "jsonl", False)
    return json.dumps(_safe_payload(args, payload), ensure_ascii=False, default=str,
                      allow_nan=False, indent=None if compact else 1,
                      separators=(",", ":") if compact else None)


def _check_output_paths(**paths):
    """Check aliases including hard links before opening any destination."""
    seen = []
    for name, raw in paths.items():
        if raw is None:
            continue
        if not str(raw).strip():
            raise ValueError("--%s requires a file path" % name)
        path = Path(raw).expanduser().resolve()
        if path.is_dir():
            raise ValueError("--%s must be a file, got a directory" % name)
        for other_name, other in seen:
            if path == other or (path.exists() and other.exists() and path.samefile(other)):
                raise ValueError("--%s and --%s must use different files" % (name, other_name))
            if path in other.parents or other in path.parents:
                raise ValueError("--%s and --%s cannot use a file as a directory" % (name, other_name))
        seen.append((name, path))


def prepare_outputs(args):
    """A diagnostic must never replace one of the inputs, including on failure."""
    from ..extractors.plugins import plugin_paths_from_env

    args._report_allowed = False
    if (getattr(args, "gzip", False) and args.out and args.out.strip()
            and not args.out.lower().endswith(".gz")):
        args.out += ".gz"
    outputs = {}
    for name in ("out", "save", "history", "csv", "report"):
        value = getattr(args, name, None)
        if value is not None:
            value = os.path.expanduser(value)
            setattr(args, name, value)
            outputs[name] = value
    if not outputs:
        return
    if args.command == "probe" and "out" in outputs:
        outputs["log"] = outputs["out"] + ".log"
    for name, value in outputs.items():
        validate_output_name(value)
        path = Path(value)
        parent = path.absolute().parent
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        if not parent.is_dir():
            raise ValueError("--%s parent is not a directory: %s" % (name, parent))
    _check_output_paths(**outputs, config=config_path())
    for name, value in outputs.items():
        dest = Path(value).resolve()
        ensure_output_target(value)
        # A Windows hard-link backup shares the read-only attribute with
        # the original. Refuse before staging or linking, never chmod either.
        if (os.name == "nt" and dest.is_file()
                and dest.stat().st_file_attributes & stat.FILE_ATTRIBUTE_READONLY):
            raise ValueError("--%s destination is read-only: %s" % (name, value))
        if (args.command == "probe" and name in ("out", "log", "history")
                and dest.is_file() and dest.stat().st_nlink > 1):
            raise ValueError("--%s cannot append to a file with multiple hard links" % name)
    for source in ("a", "b", "snapshot", "world"):
        path = getattr(args, source, None)
        if not path:
            continue
        root = Path(path).expanduser().resolve()
        if not root.is_dir():
            _check_output_paths(**outputs, **{source: path})
    for path in [*(getattr(args, "plugin", None) or []), *plugin_paths_from_env()]:
        if path:
            _check_output_paths(**outputs, plugin=path)
    args._report_allowed = True


@contextmanager
def scan_destinations(args):
    """Finish all encodings before publishing a set of related scan files.

    A single destination already has its own atomic writer. For a set, keep a
    recoverable copy beside each destination until the last replace succeeds.
    """
    targets = {key: Path(value) for key in ("csv", "out", "report")
               if (value := getattr(args, key, None))}
    if len(targets) < 2:
        if targets:
            prepare_outputs(args)
        yield {key: str(path) for key, path in targets.items()}
        return
    staged, originals, committed = {}, {}, []
    try:
        for key, path in targets.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            folder = Path(tempfile.mkdtemp(prefix=".gtnh-scan-", dir=path.parent))
            staged[key] = folder / ("new.gz" if path.suffix.lower() == ".gz" else "new")
        yield {key: str(path) for key, path in staged.items()}
        # The world scan can be long. Recheck aliases after staging.
        prepare_outputs(args)
        for key, path in targets.items():
            if path.exists():
                backup = staged[key].parent / "previous"
                try:
                    os.link(path, backup, follow_symlinks=False)
                except (OSError, NotImplementedError):
                    shutil.copy2(path, backup, follow_symlinks=False)
                originals[key] = backup
        for key, path in targets.items():
            ensure_output_target(path)
            os.replace(staged[key], path)
            committed.append(key)
            if os.name == "nt":
                # Publishing can allocate a DOS alias for an output that was
                # absent during staging. Recheck while rollback is still possible.
                _check_output_paths(**targets)
    except BaseException as exc:
        args._report_allowed = False
        failed = []
        for key in reversed(committed):
            try:
                if key in originals:
                    os.replace(originals[key], targets[key])
                else:
                    targets[key].unlink()
            except OSError:
                # Keep any backup that could not be restored.
                backup = originals.pop(key, None)
                failed.append("%s (previous: %s)" % (targets[key], backup or "none"))
        if failed:
            raise OSError("scan output failed (%s), could not restore %s" %
                          (exc, ", ".join(failed))) from exc
        raise
    finally:
        for path in (*staged.values(), *originals.values()):
            with suppress(OSError):
                path.unlink()
        for path in staged.values():
            with suppress(OSError):
                path.parent.rmdir()


def report_document(args, payload):
    command = getattr(args, "command", "")
    if getattr(args, "probe_command", None):
        command += " " + args.probe_command
    return {
        "report_format": REPORT_FORMAT,
        "tool": "gtnh-save-inspector",
        "tool_version": __version__,
        "command": command,
        "captured": now_iso(),
        "option_sources": getattr(args, "option_sources", {}),
        **payload,
    }


def _write_report(args, payload, *, destination=None):
    """Return the report even when only stdout was requested."""
    doc = report_document(args, payload)
    path = getattr(args, "report", None)
    if not path or getattr(args, "_report_written", False):
        return doc
    target = Path(destination or path).expanduser()
    ensure_output_target(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, staged = tempfile.mkstemp(prefix=".report-", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(_json_text(args, doc) + "\n")
        ensure_output_target(target)
        os.replace(staged, target)
        args._report_written = True
    finally:
        try:
            os.unlink(staged)
        except FileNotFoundError:
            pass
    return doc


def _error(args, message, code=2, *, reason=None, candidate_pids=None):
    payload = {"error": str(message), "code": code}
    args._error_emitted = True
    log = getattr(args, "_plugin_log", None)
    if log and log.tell():
        payload["plugin_output"] = log.getvalue()
    if candidate_pids:
        payload["candidate_pids"] = candidate_pids
    if reason:
        payload["reason"] = reason
    if (getattr(args, "report", None) and getattr(args, "_report_allowed", False)
            and not getattr(args, "_report_written", False)):
        try:
            status = {v: k for k, v in EXIT_CODES.items()}[code]
            _write_report(args, {
                "status": status, "exit_code": code,
                "reason": reason or "execution_error", "error": str(message),
                **({"candidate_pids": candidate_pids} if candidate_pids else {}),
            })
        except (OSError, ValueError) as exc:
            payload.update(error="%s (report: %s)" % (message, exc), code=2,
                           reason="report_write_error")
            code = 2
    if getattr(args, "json", False) or getattr(args, "jsonl", False):
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
    else:
        print("error: %s" % payload["error"], file=sys.stderr)
    return code
