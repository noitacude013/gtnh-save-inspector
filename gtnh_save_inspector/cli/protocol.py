"""CLI wire formats, output path validation and atomic test reports."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from contextlib import contextmanager, suppress
from pathlib import Path

from .. import __version__
from ..config import comparison_path, config_path, guard_output_directory
from ..core.snapshot import SNAPSHOT_INTEGER_ROOTS, now_iso
from ..core.world import ensure_output_target, validate_output_name
from ..json_wire import REPORT_INTEGER_ROOTS, wire_numbers

REPORT_FORMAT = 1
EXIT_CODES = {"PASS": 0, "FAIL": 1, "ERROR": 2, "INCONCLUSIVE": 3}


def configure_stdio():
    """Pipes on Windows otherwise inherit the system code page."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure") and not stream.isatty():
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")


def _safe_payload(args, payload):
    roots = ()
    command = getattr(args, "command", None)
    if isinstance(payload, dict) and {"format", "snapshot", "entries"} <= payload.keys():
        roots = SNAPSHOT_INTEGER_ROOTS
    elif isinstance(payload, dict) and "report_format" in payload:
        roots = REPORT_INTEGER_ROOTS
    elif isinstance(payload, dict) and command in ("scan", "diff", "machines", "probe"):
        # Summary groups, watch frames and JSONL rows are independent documents.
        roots = payload.keys()
    elif command == "probe" and isinstance(payload, list) and getattr(args, "safe_integers", False):
        # Keep probe dump's top-level array. Each machine carries its own paths.
        return [_safe_payload(args, row) for row in payload]
    elif command in ("show", "dump") and getattr(args, "json", False):
        roots = ("fields", "nbt", "pos")
    return wire_numbers(payload, safe_integers=getattr(args, "safe_integers", False),
                        integer_roots=roots)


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
        path = Path(raw).expanduser()
        identity = comparison_path(path)
        if path.is_dir():
            raise ValueError("--%s must be a file, got a directory" % name)
        for other_name, other, other_identity in seen:
            if identity == other_identity or (path.exists() and other.exists() and path.samefile(other)):
                raise ValueError("--%s and --%s must use different files" % (name, other_name))
            if identity in other_identity.parents or other_identity in identity.parents:
                raise ValueError("--%s and --%s cannot use a file as a directory" % (name, other_name))
        seen.append((name, path, identity))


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
        guard_output_directory(path.parent)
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
            # Snapshot.save detects compression by the final characters,
            # including a file named exactly ".gz" (whose Path.suffix is "").
            staged[key] = folder / ("new.gz" if path.name.lower().endswith(".gz") else "new")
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
                _check_output_paths(**targets, config=config_path())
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


def _unchanged_report(target, receipt):
    """Never correct a verdict that a different caller replaced or edited."""
    previous, digest = receipt
    if not target.is_file():
        return False
    with target.open("rb") as handle:
        current = os.fstat(handle.fileno())
        return (os.path.samestat(previous, current) and current.st_nlink == 1
                and current.st_size == previous.st_size and current.st_mtime_ns == previous.st_mtime_ns
                and hashlib.sha256(handle.read(previous.st_size + 1)).digest() == digest)


def _write_report(args, payload, *, destination=None):
    """Return the report even when only stdout was requested."""
    doc = report_document(args, payload)
    path = getattr(args, "report", None)
    # Printing or flushing stdout can fail after a successful file commit.
    # Only correct a verdict still owned by this invocation.
    correction = getattr(args, "_verdict_receipt", None) if doc.get("status") == "ERROR" else None
    if not path or (getattr(args, "_report_written", False) and not correction):
        return doc
    target = Path(destination or path).expanduser()
    ensure_output_target(target)
    if not correction:
        target.parent.mkdir(parents=True, exist_ok=True)
    fd, staged = tempfile.mkstemp(prefix=".report-", suffix=".tmp", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            data = (_json_text(args, doc) + "\n").encode("utf-8")
            stream.write(data)
        receipt = (os.stat(staged), hashlib.sha256(data).digest()) if doc.get("status") != "ERROR" else None
        ensure_output_target(target)
        if correction and not _unchanged_report(target, correction):
            return doc
        os.replace(staged, target)
        args._report_written = True
        args._verdict_receipt = receipt
    finally:
        try:
            os.unlink(staged)
        except FileNotFoundError:
            pass
    return doc


def _error(args, message, code=2, *, reason=None, candidate_pids=None, emit=True):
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
            and (not getattr(args, "_report_written", False) or
                 (code == 2 and getattr(args, "_verdict_receipt", None)))):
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
    if not emit:
        return code  # The diagnostic stream itself failed, or already reported this error.
    if getattr(args, "json", False) or getattr(args, "jsonl", False):
        print(json.dumps(payload, ensure_ascii=False), file=sys.stderr)
    else:
        print("error: %s" % payload["error"], file=sys.stderr)
    return code
