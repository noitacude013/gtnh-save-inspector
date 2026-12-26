"""Local HTTP API and static-file server for the GUI.

Only binds to loopback by default and requires a per-run token, so other local
applications cannot call the API by accident.  The browser window (or pywebview) just
talks to this server; all game/save access stays in Python.
"""

from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
import mimetypes
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import urllib.parse
import zipfile
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .. import __version__, config as config_module, services
from ..core.snapshot import Snapshot, _restore_integer_paths, load_json, now_iso
from ..core.nbt import NbtError
from ..core.region import RegionError
from ..core.world import WorldError, ensure_output_target, inside_world, level_file, open_world, validate_output_name
from ..dimensions import dimension_id_of
from ..json_wire import REPORT_INTEGER_ROOTS, wire_numbers
from ..machines import (
    get_active_profile,
    global_profile,
    profile_for_pack,
    registry as machine_registry,
    set_active_profile,
)
from ..filters import filter_entries, matches, parse_filters, resolve_field
from ..live.convert import agent_filter, live_candidates, multiblocks_only, selects_all
from ..live.sampler import read_complete
from ..live.attach import probe_integer, probe_paths, session_stop_path, stop_acknowledged, stop_session
from ..live import (
    AttachError,
    attach_agent,
    clear_stop_flag,
    machine_to_entry,
    read_samples,
)
from ..live.changes import diff_entries, filter_changes
from ..live.evidence import valid_matches
from ..live.findgame import AmbiguousGameError, find_game_pid, find_games, process_alive

STATIC_DIR = Path(__file__).with_name("static")
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
}


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


@dataclass
class _PendingStop:
    pid: int
    flag: Path
    out: str
    requested: bool = True


@dataclass(frozen=True)
class _LiveFrame:
    """One captured frame, independent of the lifetime of its probe thread."""
    id: str
    snapshot: Snapshot


def _job_id() -> str:
    return secrets.token_hex(6)


def _default_saves_dir() -> str:
    configured = config_module.get_value("saves")
    if configured:
        return configured
    return os.path.join(os.getcwd(), "saves")


def _as_list(value):
    if value is None:
        return []
    if isinstance(value, str) or type(value) is int:
        return [value]
    return list(value)


def _validate_selectors(body, *keys):
    """A nonempty input made of separators must never mean 'all'."""
    for key in keys:
        value = body.get(key)
        if value is None:
            continue
        items = value if key not in ("machine", "mte") and isinstance(value, list) else [value]
        for item in items:
            if key == "dims" and type(item) is int:
                continue
            if not isinstance(item, str) or (item.strip() and not item.replace(",", "").strip()):
                raise ApiError(f"invalid {key} selector")


class GuiServer:
    def __init__(self, host: str = "127.0.0.1", port: int = 0, workspace: str = None,
                 *, profile_override: str = None):
        self.host = host
        self.profile_override = profile_override
        self.token = secrets.token_urlsafe(18)
        if workspace is None:
            workspace = str(config_module.workspace_path())
        self.workspace = os.path.abspath(workspace)
        if inside_world(self.workspace):
            raise ValueError("Workspace must be outside Minecraft world directories")
        config_module.guard_output_directory(self.workspace)
        os.makedirs(self.workspace, exist_ok=True)
        self._jobs = {}
        self._job_lock = threading.Lock()
        self._snapshots = []
        self._snapshot_cache = {}
        self._snapshot_stat = {}
        self._snapshot_lock = threading.Lock()
        self._live = None
        self._live_config = None
        self._last_frame = None
        self._pending_stop = None
        self._live_lock = threading.Lock()
        self._probe_lock = threading.Lock()
        self._prune_workspace()
        self._config_lock = threading.Lock()
        self._closing = False
        self._httpd = ThreadingHTTPServer((host, int(port)), _make_handler(self))
        self._thread = None
        self._closed = False
        self._started = False

    # -- lifecycle ---------------------------------------------------------
    @property
    def port(self) -> int:
        return self._httpd.server_address[1]

    @property
    def url(self) -> str:
        host = self.host
        if host in ("0.0.0.0", "::", ""):
            host = "127.0.0.1"
        if ":" in host and not host.startswith("["):
            host = "[%s]" % host
        return "http://%s:%d/?token=%s" % (host, self.port, self.token)

    def start(self) -> "GuiServer":
        if self._started:
            return self
        if self._closed:
            raise RuntimeError("this GuiServer was stopped; create a new instance")
        self._closed = False
        self._closing = False
        self._started = True
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._closing = True
        with self._job_lock:
            for job in self._jobs.values():
                if job["status"] == "running":
                    job["cancel"].set()
        try:
            with self._probe_lock:
                self._stop_watch()
        finally:
            if self._started:
                self._httpd.shutdown()
                self._started = False
            self._httpd.server_close()
            self._closed = True

    # -- helpers -----------------------------------------------------------
    WORKSPACE_KEEP = 100
    # A saved snapshot or CSV is evidence, even when its name starts with
    # "probe-" or "inspect-". Only sampler output and its companion log expire.
    _SESSION_FILE = re.compile(r"(probe|inspect)-([1-9][0-9]{0,9})-[1-9][0-9]{18}\.jsonl(\.log)?")

    def _prune_workspace(self, keep=None, *, preview=False, revision=None) -> dict:
        keep = self.WORKSPACE_KEEP if keep is None else max(0, int(keep))
        with self._live_lock:
            active = [session.out for session in (self._live, self._pending_stop) if session]
        protected = {path + suffix for path in active for suffix in ("", ".log")}
        with self._snapshot_lock:
            registered = set(self._snapshots)
        counts = dict(probe=0, inspect=0, logs=0, snapshots=0, exports=0, active=0)
        processes = {}
        generated = []
        try:
            names = os.listdir(self.workspace)
        except OSError as exc:
            if preview or revision is not None:
                raise ApiError(str(exc)) from exc
            return {"removed": 0, "kept": 0}
        for name in names:
            path = os.path.join(self.workspace, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            if (name.lower().endswith((".json", ".json.gz"))
                    or services.normalize_path(path) in registered):
                counts["snapshots"] += 1
                continue
            if name.lower().endswith(".csv"):
                counts["exports"] += 1
                continue
            match = self._SESSION_FILE.fullmatch(name)
            if not match:
                continue
            kind, pid, log = match.groups()
            if int(pid) > 2**31 - 1:
                continue
            # Another GUI instance may be sampling in the same workspace.
            if pid not in processes:
                processes[pid] = process_alive(int(pid))
            if path in protected or processes[pid]:
                counts["active"] += 1
                continue
            try:
                stat = os.stat(path)
            except OSError:
                continue
            generated.append((stat.st_mtime_ns, path, stat.st_size, "logs" if log else kind))
        generated.sort(reverse=True)
        candidates = generated[keep:]
        stamp = hashlib.sha256(repr(candidates).encode("utf-8")).hexdigest()
        if revision is not None and revision != stamp:
            raise ApiError("Workspace changed. Preview cleanup again.", 409)
        removed = 0
        for mtime, path, size, kind in candidates:
            counts[kind] += 1
            if preview:
                continue
            try:
                stat = os.stat(path, follow_symlinks=False)
                if stat.st_mtime_ns != mtime or stat.st_size != size or os.path.islink(path):
                    continue
                os.unlink(path)
                removed += 1
            except OSError:
                continue
        return {
            "workspace": self.workspace, "counts": counts, "revision": stamp,
            "candidates": len(candidates), "removed": removed, "kept": len(generated) - removed,
        }

    def _configured_profile(self):
        """Pack profile effective for this request (None = auto-detect).

        An explicit CLI override lasts for this session. The saved preference
        remains editable for the next session.
        """
        if self.profile_override:
            return (None if self.profile_override == "auto"
                    else profile_for_pack(self.profile_override))
        pack = self._configured_pack()
        if pack:
            return profile_for_pack(pack)
        return global_profile()

    def _configured_pack(self) -> str:
        with self._config_lock:
            config = config_module.load()
        pack = config.get("profile")
        return pack.strip() if isinstance(pack, str) else ""

    def _effective_pack(self, requested=None) -> str:
        """Use the same effective profile for the catalog and the scan."""
        if requested:
            return "" if requested == "auto" else requested
        pinned = self._configured_profile()
        return pinned.pack if pinned is not None else ""

    def _export_dir(self, fmt: str) -> str:
        key = "snapshot_dir" if fmt == "snapshot" else "csv_dir"
        with self._config_lock:
            config = config_module.load()
        configured = config.get(key)
        directory = configured or self.workspace
        directory = os.path.abspath(os.path.expanduser(str(directory)))
        validate_output_name(directory)
        if inside_world(directory):
            raise ApiError("Choose an export directory outside Minecraft worlds")
        try:
            config_module.guard_output_directory(directory)
            os.makedirs(directory, exist_ok=True)
        except (OSError, ValueError) as exc:
            raise ApiError("cannot create export directory: %s" % exc)
        if not os.path.isdir(directory):
            raise ApiError("export path is not a directory: %s" % directory)
        return directory

    def _export_roots(self) -> list:
        roots = {services.normalize_path(self.workspace)}
        with self._config_lock:
            config = config_module.load()
        for key in ("snapshot_dir", "csv_dir"):
            value = config.get(key)
            if isinstance(value, str) and value.strip():
                roots.add(services.normalize_path(value))
        return roots

    def _is_export_path(self, target: str) -> bool:
        target = services.normalize_path(target)
        for root in self._export_roots():
            if target == root or target.startswith(root + os.sep):
                return True
        return False

    def _job_update(self, job: dict, progress: float, message: str) -> None:
        with self._job_lock:
            job["progress"] = max(0.0, min(1.0, progress))
            job["message"] = message

    @staticmethod
    def _revision(path: str, stat=None) -> str:
        if stat is None:
            stat = os.stat(path)
        return "%s-%s-%s" % (stat.st_ino, stat.st_mtime_ns, stat.st_size)

    def _add_snapshot(self, path: str) -> dict:
        path = services.normalize_path(path)
        signature = self._revision(path)
        summary = services.snapshot_summary(path)
        if signature != self._revision(path):
            raise ValueError("Snapshot changed while reading. Refresh and retry.")
        return self._remember_snapshot(path, summary, signature)

    def _remember_snapshot(self, path, summary, signature):
        summary = dict(summary, path=path, revision=signature)
        with self._snapshot_lock:
            self._snapshot_cache[path] = summary
            self._snapshot_stat[path] = signature
            if path not in self._snapshots:
                self._snapshots.append(path)
        return summary

    def _list_snapshots(self) -> list:
        # Pick up manually saved snapshots after a restart, including exports
        # sent to the user's configured snapshot directory. Never recurse.
        roots = {services.normalize_path(self.workspace)}
        with self._config_lock:
            configured = config_module.load().get("snapshot_dir")
        if isinstance(configured, str) and configured.strip():
            roots.add(services.normalize_path(configured))
        with self._snapshot_lock:
            paths = set(self._snapshots)
            cache = dict(self._snapshot_cache)
            signatures = dict(self._snapshot_stat)
        for root in roots:
            try:
                with os.scandir(root) as directory:
                    for item in directory:
                        if (item.name.lower().endswith((".json", ".json.gz"))
                                and item.is_file(follow_symlinks=False)):
                            paths.add(services.normalize_path(item.path))
            except OSError:
                continue
        result = []
        for path in sorted(paths):
            try:
                stat = os.stat(path)
                signature = self._revision(path, stat)
            except OSError:
                with self._snapshot_lock:
                    if path in self._snapshots:
                        self._snapshots.remove(path)
                    self._snapshot_cache.pop(path, None)
                    self._snapshot_stat.pop(path, None)
                continue
            try:
                summary = (cache[path] if path in cache and signatures.get(path) == signature
                           else self._add_snapshot(path))
            except Exception:  # noqa: BLE001
                continue
            # Compare instants across time zones. Older snapshots only record
            # whole seconds, so use the file time to break ties for A/B.
            try:
                captured = str(summary.get("captured") or "").replace("Z", "+00:00")
                timestamp = datetime.fromisoformat(captured).timestamp()
            except (ValueError, OSError, OverflowError):
                timestamp = stat.st_mtime
            result.append(((timestamp, stat.st_mtime_ns),
                           dict(summary, managed=os.path.dirname(path) in roots)))
        result.sort(key=lambda pair: pair[0])
        return [summary for _, summary in result]

    # -- jobs --------------------------------------------------------------
    def start_scan_job(self, body: dict) -> dict:
        if not isinstance(body, dict):
            raise ApiError("scan body must be a JSON object")
        world = body.get("world")
        if not world:
            raise ApiError("world is required")
        _validate_selectors(body, "mte", "dims", "where")
        for key in ("top", "limit", "jobs"):
            if body.get(key) not in (None, ""):
                try:
                    int(body[key])
                except (TypeError, ValueError):
                    raise ApiError("%s must be an integer" % key)
        job = {
            "id": _job_id(),
            "status": "running",
            "progress": 0.0,
            "message": "starting",
            "created": time.time(),
            "result": None,
            "error": None,
            "cancel": threading.Event(),
        }
        with self._job_lock:
            self._jobs[job["id"]] = job
            finished = [
                value for value in self._jobs.values() if value["status"] != "running"
            ]
            if len(finished) > 20:
                for old in finished[:-20]:
                    self._jobs.pop(old["id"], None)
        thread = threading.Thread(
            target=self._run_scan_job, args=(job, dict(body)), daemon=True
        )
        job["thread"] = thread
        thread.start()
        return {"id": job["id"]}

    def _run_scan_job(self, job: dict, body: dict) -> None:
        try:
            set_active_profile(self._configured_profile())
            world_path = body["world"]
            snapshot_name = body.get("snapshot_name") or ""

            def progress(fraction, dim, count):
                self._job_update(job, fraction * 0.95, "scanned %s (%d entries)" % (dim, count))

            result = services.scan(
                world_path,
                dims=_as_list(body.get("dims")) or None,
                mte=body.get("mte") or None,
                where=_as_list(body.get("where")) or None,
                sort=body.get("sort") or None,
                top=int(body["top"]) if body.get("top") else None,
                limit=int(body["limit"]) if body.get("limit") else None,
                include_fallback=bool(body.get("all")),
                fast=bool(body.get("fast")),
                jobs=max(1, int(body.get("jobs") or 1)),
                with_stats=True,
                progress=progress,
                cancel=job["cancel"],
            )
            result["captured"] = now_iso()

            def finish(name=None, staged=None):
                # Reading and encoding a large snapshot must not block a cancel.
                # Only the final no-clobber publish and status transition share
                # the lock with cancel_job, so either action can win, not both.
                if job["cancel"].is_set():
                    raise services.ScanCancelled()
                if staged:
                    signature = self._revision(staged)
                    summary = services.snapshot_summary(staged)
                    if self._revision(staged) != signature:
                        raise ApiError("Snapshot changed during export. Retry the scan.", 409)
                with self._job_lock:
                    if job["cancel"].is_set():
                        raise services.ScanCancelled()
                    if staged:
                        _, path = _publish_export(self.workspace, name, staged)
                        path = services.normalize_path(path)
                        result["snapshot"] = self._remember_snapshot(path, summary, signature)
                    job["result"] = result
                    job["status"] = "done"
                    job["progress"] = 1.0
                    job["message"] = "%d entries" % len(result["entries"])

            if job["cancel"].is_set():
                raise services.ScanCancelled()
            if body.get("snapshot"):
                name = _clean_name(
                    snapshot_name or "snapshot-%s.json" % datetime.now().strftime("%Y%m%d-%H%M%S-%f")
                )
                if not name.lower().endswith((".json", ".json.gz")):
                    name += ".json"
                snapshot = Snapshot(
                    captured=result["captured"],
                    source=result["world"]["path"],
                    world_name=result["world"]["name"],
                    entries=result["entries"],
                    meta=_snapshot_meta(body, result),
                )
                with _new_export(self.workspace, name) as (_, staged):
                    snapshot.save(staged)
                    finish(name, staged)
            else:
                finish()
        except services.ScanCancelled:
            with self._job_lock:
                job["status"] = "cancelled"
                job["message"] = "cancelled"
        except Exception as exc:  # noqa: BLE001 - surfaced to the UI
            with self._job_lock:
                job["status"] = "error"
                job["error"] = str(exc)
                job["message"] = str(exc)

    def get_job(self, job_id: str) -> dict:
        with self._job_lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ApiError("unknown job", 404)
            return {
                "id": job["id"],
                "status": job["status"],
                "progress": job["progress"],
                "message": job["message"],
                "error": job["error"],
                "result": job["result"],
            }

    def cancel_job(self, job_id: str) -> dict:
        with self._job_lock:
            job = self._jobs.get(job_id)
            if job is None:
                raise ApiError("unknown job", 404)
            if job["status"] == "running":
                job["cancel"].set()
                job["message"] = "cancelling"
                return {"id": job_id, "status": "cancelling"}
            return {"id": job_id, "status": job["status"]}

    # -- live probe --------------------------------------------------------
    def _pending_stop_state(self):
        """Retry an unwritten request or poll an existing one without reattaching."""
        with self._live_lock:
            pending = self._pending_stop
            if pending is None:
                return None
            pid, flag, out = pending.pid, pending.flag, pending.out
            live = self._live
            if process_alive(pid):
                if pending.requested:
                    confirmed = stop_acknowledged(flag, out)
                else:
                    # A missing flag means acknowledgement only after a successful
                    # write. A sharing violation can prevent the initial rename.
                    try:
                        confirmed = stop_session(flag, out, timeout=0)
                    except OSError as exc:
                        return {"status": "stopping", "pid": pid, "error": str(exc)}
                    pending.requested = True
                if not confirmed:
                    return live.state() if live else {"status": "stopping", "pid": pid}
            self._pending_stop = None
            self._live = None
            if live is not None:
                self._last_frame = live.frame
        _unlink(flag)
        if live is not None:
            live.finish_stop()
            return live.state()
        _cleanup_later([out, out + ".log"])
        return {"status": "stopped", "pid": pid}

    def _stop_watch(self, *, require_ack=False):
        """Called under _probe_lock. A second attach must wait for the first stop."""
        state = self._pending_stop_state()
        if state is None:
            with self._live_lock:
                live = self._live
            if live is None:
                return {"status": "disconnected"}
            live.stop()
            state = live.state()
            with self._live_lock:
                self._live_config = None
                if state["status"] == "stopping":
                    self._pending_stop = _PendingStop(live.pid, live.stop_path, live.out)
                else:
                    self._last_frame = live.frame
                    self._live = None
        if require_ack and state["status"] == "stopping":
            raise ApiError("Waiting for the game to acknowledge the previous stop", 409)
        return state

    def live_state(self) -> dict:
        pending = self._pending_stop_state()
        if pending is not None:
            return pending
        with self._live_lock:
            live = self._live
        if live is None:
            return {"status": "disconnected"}
        return live.state()

    def connect_live(self, body: dict) -> dict:
        with self._probe_lock:
            if self._closing:
                raise ApiError("GUI server is closing", 409)
            _validate_selectors(body, "machine", "dims", "where", "until")
            where = _filter_list(body.get("where"))
            until = _filter_list(body.get("until"))
            try:
                parse_filters(where)
                parse_filters(until)
            except ValueError as exc:
                raise ApiError("invalid filter: %s" % exc)
            pid = self._resolve_pid(body.get("pid"))
            dims = _filter_list(body.get("dims"))
            try:
                profile = self._configured_profile()
                agent_filter(body.get("machine"), profile)
                for dim in dims:
                    dim_id = dimension_id_of(dim)
                    if dim_id is None:
                        raise ApiError("invalid probe dimension: %s" % dim)
                    probe_integer(dim_id, "dim")
            except ValueError as exc:
                raise ApiError(str(exc))
            config = dict(
                pid=pid, profile=profile,
                world=body.get("world") or None,
                machine=body.get("machine") or None,
                dims=dims,
                max_machines=_int_value(body.get("max"), 500, "max", minimum=0),
                interval=_int_value(body.get("interval"), 1000, "interval",
                                    minimum=0, maximum=(1 << 63) - 1),
                include_fallback=bool(body.get("all")),
                where=where,
                until=until,
                changes=bool(body.get("changes")),
                min_delta=_int_value(body.get("min_delta"), 0, "min_delta",
                                     minimum=0, maximum=None),
            )
            self._stop_watch(require_ack=True)
            live = LiveSession(self, **config)
            if self._closing:
                live.stop()
                raise ApiError("GUI server is closing", 409)
            with self._live_lock:
                self._live = live
                self._last_frame = None
                self._live_config = config if live.can_resume() else None
            return live.state()

    def stop_live(self) -> dict:
        with self._probe_lock:
            return self._stop_watch()

    def save_live_snapshot(self, frame_id=None) -> dict:
        with self._live_lock:
            live = self._live
            frame = self._last_frame
            if live is not None:
                with live.lock:
                    # The sampler may already be ahead of the GUI. Requests
                    # from older API clients still save the latest sample.
                    frame = live.displayed_frame if frame_id is not None else live.frame
        if frame_id is not None and (frame is None or frame.id != frame_id):
            raise ApiError("The displayed sample changed. Check the latest frame and retry.", 409)
        if frame is None:
            raise ApiError("no live entries to save")
        directory = self._export_dir("snapshot")
        name = "live-%s.json" % datetime.now().strftime("%Y%m%d-%H%M%S-%f")
        with _new_export(directory, name) as (_, staged):
            frame.snapshot.save(staged)
            _, path = _publish_export(directory, name, staged)
        return self._add_snapshot(path)

    def _resolve_pid(self, value) -> int:
        if value is None or value == "" or value == "auto":
            try:
                found = find_game_pid(force=True)
            except AmbiguousGameError as exc:
                raise ApiError(str(exc), 409) from exc
            if not found:
                raise ApiError("no running GTNH game found (try probe find)")
            return int(found["pid"])
        try:
            return probe_integer(value, "pid", minimum=1)
        except ValueError:
            raise ApiError("invalid pid: %r" % (value,))

    def _resume_watch(self, config):
        if not config or self._closing:
            return False
        try:
            resumed = LiveSession(self, **config)
        except (OSError, ValueError, ApiError):
            return False
        with self._live_lock:
            self._live = resumed
            self._last_frame = None
            active = resumed.can_resume()
            self._live_config = config if active else None
        return active

    def live_inspect(self, mode: str, body: dict) -> dict:
        with self._probe_lock:
            if self._closing:
                raise ApiError("GUI server is closing", 409)
            pid = self._resolve_pid(body.get("pid"))
            dim = _int_value(body.get("dim"), None, "dim", required=True)
            if mode == "chunk":
                x = _int_value(body.get("x"), None, "x", required=True)
                z = _int_value(body.get("z"), None, "z", required=True)
                extra = "x=%d;z=%d" % (x, z)
            else:
                raw_pos = body.get("pos")
                if isinstance(raw_pos, str):
                    parts = [part.strip() for part in raw_pos.split(",")]
                elif isinstance(raw_pos, list):
                    parts = raw_pos
                else:
                    raise ApiError("pos must be x,y,z")
                if len(parts) != 3:
                    raise ApiError("pos must be x,y,z")
                try:
                    positions = [probe_integer(value, "pos") for value in parts]
                except ValueError as exc:
                    raise ApiError(str(exc))
                extra = "pos=%s" % ",".join(str(value) for value in positions)
            with self._live_lock:
                resume_config = (self._live_config if self._live and self._live.can_resume()
                                 else None)
            self._stop_watch(require_ack=True)
            watch_stopped = resume_config is not None
            out = os.path.join(
                self.workspace, "inspect-%d-%d.jsonl" % (pid, time.time_ns())
            )
            stop = session_stop_path(pid)
            clear_stop_flag(pid)
            agent_args = probe_paths(out, stop) + ";mode=%s;dim=%d;%s" % (mode, dim, extra)
            try:
                attach_agent(pid, agent_args, java=config_module.get_value("java"))
            except AttachError as exc:
                self._resume_watch(resume_config)
                raise ApiError(str(exc), 502)
            ended = False
            interrupted = False
            try:
                deadline = time.monotonic() + 20
                result = None
                while time.monotonic() < deadline:
                    try:
                        samples = read_samples(out, session=stop.name)
                    except (OSError, FileNotFoundError):
                        samples = []
                    for sample in samples:
                        if sample.get("status") in ("stopped", "done"):
                            ended = True
                            interrupted = sample["status"] == "stopped"
                            break
                        if sample.get("mode") == mode or sample.get("status") in (
                            "error",
                            "no-server",
                        ):
                            result = sample
                    if result or ended:
                        break
                    time.sleep(0.15)
            finally:
                try:
                    confirmed = ended or stop_session(stop, out)
                except OSError as exc:
                    with self._live_lock:
                        self._pending_stop = _PendingStop(pid, stop, out, requested=False)
                    raise ApiError("cannot request inspection stop: %s" % exc, 500) from exc
                if confirmed:
                    _cleanup_later([out, out + ".log"])
                else:
                    with self._live_lock:
                        self._pending_stop = _PendingStop(pid, stop, out)
            # A newer CLI attach owns the sampler. Resuming our watch here
            # would immediately interrupt it.
            if interrupted:
                raise ApiError("Inspection stopped or superseded by another probe", 409)
            watch_resumed = confirmed and self._resume_watch(resume_config)
            if result is None:
                raise ApiError("no response from the game (timeout)", 504)
            if result.get("status") == "error":
                raise ApiError(result.get("message") or "inspection failed")
            if result.get("status") == "no-server":
                raise ApiError("game is on the title screen; load a world first")
            result = dict(result)
            result["watch_stopped"] = watch_stopped
            result["watch_resumed"] = watch_resumed
            return result

    def handle_api(self, method: str, path: str, query: dict, body):
        value = lambda key, default=None: (query.get(key) or [default])[0]
        if method == "GET" and path == "/api/version":
            return 200, {"tool": "gtnh-save-inspector", "version": __version__}
        if path == "/api/config":
            if method == "GET":
                return 200, {"config": config_module.load(), "path": str(config_module.config_path())}
            if method == "POST":
                if not isinstance(body, dict):
                    raise ApiError("config body must be an object")
                with self._config_lock:
                    updates = {}
                    for key in ("world", "saves", "pid", "java", "language", "theme",
                                "snapshot_dir", "csv_dir", "profile"):
                        if key not in body:
                            continue
                        value = body[key]
                        if key == "pid":
                            if isinstance(value, str):
                                value = value.strip().lower() or None
                            if value is not None and value != "auto":
                                try:
                                    value = probe_integer(value, "pid", minimum=1)
                                except ValueError as exc:
                                    raise ApiError(str(exc)) from exc
                        elif value is not None and not isinstance(value, str):
                            raise ApiError("%s must be a string" % key)
                        if key == "profile" and value:
                            if profile_for_pack(value) is None:
                                raise ApiError("unknown pack profile %r" % value)
                        if key in ("world", "saves", "csv_dir", "snapshot_dir") and value:
                            value = os.path.abspath(os.path.expanduser(value))
                        updates[key] = value
                    _, config = config_module.update(updates)
                    return 200, {"config": config}
            raise ApiError("method not allowed", 405)
        if path == "/api/machines" and method == "GET":
            registry = machine_registry()
            requested_pack = self._effective_pack(value("profile")) or None
            profiles = [
                {
                    "pack": profile.pack,
                    "gt_jar": profile.gt_jar,
                    "generated": profile.generated,
                    "classes": profile.class_count,
                    "ids": len(profile._machines),
                }
                for profile in registry.profiles
            ]
            try:
                catalog = services.machine_catalog(requested_pack)
            except ValueError as exc:
                raise ApiError(str(exc))
            return 200, {
                "profiles": profiles,
                "profile": requested_pack or "",
                "profile_override": self.profile_override,
                "machines": catalog,
            }
        if path == "/api/worlds" and method == "GET":
            directory = value("dir") or _default_saves_dir()
            preferred = value("preferred")
            try:
                worlds = services.list_worlds(directory)
            except (WorldError, OSError) as exc:
                if not preferred:
                    raise ApiError(str(exc))
                worlds = []
            data = {"dir": directory, "worlds": worlds}
            if preferred:
                # A configured default can be a single backup or a save outside
                # the browsing directory. Never substitute the first child.
                target = services.normalize_path(preferred)
                selected = next((item for item in worlds
                                 if services.normalize_path(item["path"]) == target), None)
                if selected is None:
                    try:
                        if os.path.isfile(target) or level_file(target):
                            selected = services.world_summary(open_world(preferred))
                    except (WorldError, OSError, zipfile.BadZipFile):
                        pass
                    if selected is not None:
                        worlds.insert(0, selected)
                data["preferred"] = selected["path"] if selected else None
            return 200, data
        if path == "/api/jobs/scan" and method == "POST":
            return 202, self.start_scan_job(body or {})
        if path.startswith("/api/jobs/") and method == "GET":
            parts = path.strip("/").split("/")
            if len(parts) == 3:
                return 200, self.get_job(parts[2])
        if path.startswith("/api/jobs/") and method == "POST":
            parts = path.strip("/").split("/")
            if len(parts) == 4 and parts[3] == "cancel":
                return 200, self.cancel_job(parts[2])
        if path == "/api/entry" and method == "GET":
            world = value("world")
            raw_pos = value("pos")
            if not world or not raw_pos:
                raise ApiError("world and pos are required")
            try:
                pos = [int(part.strip()) for part in str(raw_pos).split(",")]
            except ValueError:
                raise ApiError("pos must be x,y,z")
            if len(pos) != 3:
                raise ApiError("pos must be x,y,z")
            pack = value("profile")
            # A limited scan may finish before there is enough evidence to
            # select a pack. Reproduce its per-record choice in the detail pane.
            unresolved = pack == "unresolved"
            profile = profile_for_pack(pack) if pack else self._configured_profile()
            if pack and not unresolved and profile is None:
                raise ApiError("unknown pack profile %r" % pack)
            previous = get_active_profile()
            set_active_profile(profile)
            try:
                detail = services.entry_detail(world, value("dim") or "overworld", pos,
                                               infer_profile=not unresolved, strict=True, local_preview=True)
            except (WorldError, RegionError, NbtError, OSError, ValueError,
                    zipfile.BadZipFile, zlib.error, EOFError) as exc:
                raise ApiError(str(exc))
            finally:
                set_active_profile(previous)
            if detail is None:
                raise ApiError("no tile entity at %s" % raw_pos, 404)
            return 200, detail
        if path == "/api/snapshots" and method == "GET":
            return 200, {"snapshots": self._list_snapshots()}
        if path == "/api/snapshots/entry" and method == "GET":
            target = services.normalize_path(value("path") or "")
            with self._snapshot_lock:
                if target not in self._snapshots:
                    raise ApiError("Import this snapshot first.", 404)
            try:
                pos = [int(part.strip()) for part in str(value("pos") or "").split(",")]
            except ValueError:
                raise ApiError("pos must be x,y,z")
            dim = value("dim")
            if not dim or len(pos) != 3:
                raise ApiError("dim and pos=x,y,z are required")
            try:
                revision = value("revision") or self._revision(target)
                if revision != self._revision(target):
                    raise ApiError("Snapshot changed. Refresh and compare again.", 409)
                entry = services.snapshot_entry(services.load_snapshot(target), dim, pos)
                if revision != self._revision(target):
                    raise ApiError("Snapshot changed. Refresh and compare again.", 409)
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise ApiError(str(exc)) from exc
            return 200, {"entry": entry}
        if path == "/api/snapshots/import" and method == "POST":
            if body is None:
                body = {}
            if not isinstance(body, dict):
                raise ApiError("import body must be a JSON object")
            snapshot_path = body.get("path")
            if not snapshot_path:
                raise ApiError("path is required")
            snapshot_path = os.path.expanduser(str(snapshot_path))
            try:
                return 200, self._add_snapshot(snapshot_path)
            except (OSError, EOFError, zlib.error) as exc:
                raise ApiError(str(exc)) from exc
            except (TypeError, ValueError) as exc:
                # A CLI test report can reference other files. Treat paths as
                # plain display text. Keep the snapshot reader's duplicate-key
                # and number checks when trying the report format.
                try:
                    report = load_json(snapshot_path)
                except (OSError, EOFError, zlib.error, ValueError) as invalid:
                    raise ApiError(f"Invalid snapshot or report JSON: {invalid}") from invalid
                if not isinstance(report, dict) or "report_format" not in report:
                    raise ApiError(str(exc)) from exc
                if (type(report["report_format"]) is not int or report["report_format"] != 1
                        or not isinstance(report.get("command"), str) or not report["command"].strip()
                        or not isinstance(report.get("status"), str) or not report["status"].strip()):
                    raise ApiError("Invalid CLI report format. Expected report_format 1, command and status.")
                try:
                    _restore_integer_paths(report, roots=REPORT_INTEGER_ROOTS, label="report")
                except ValueError as invalid:
                    raise ApiError(str(invalid)) from invalid
                return 200, {"report": report, "path": snapshot_path}
        if path == "/api/diff" and method == "POST":
            body = body or {}
            if not isinstance(body, dict):
                raise ApiError("diff body must be a JSON object")
            if not body.get("a") or not body.get("b"):
                raise ApiError("a and b snapshot paths are required")
            _validate_selectors(body, "machine", "ignore")
            try:
                paths = [services.normalize_path(body[key]) for key in ("a", "b")]
                if body.get("require_distinct") and os.path.samefile(*paths):
                    raise ApiError("Choose two different snapshots", 409)
                revisions = [self._revision(target) for target in paths]
                for key, revision in zip(("a_revision", "b_revision"), revisions):
                    if body.get(key) and body[key] != revision:
                        raise ApiError("Snapshot changed. Refresh and compare again.", 409)
                result = services.diff_files(
                    body.get("a"),
                    body.get("b"),
                    ignore=_as_list(body.get("ignore")),
                    machine=body.get("machine") or None,
                    allow_partial=body.get("allow_partial") is True,
                )
                if revisions != [self._revision(target) for target in paths]:
                    raise ApiError("Snapshot changed. Refresh and compare again.", 409)
                result["revisions"] = dict(zip(("a", "b"), revisions))
            except (OSError, ValueError, TypeError, KeyError) as exc:
                raise ApiError(str(exc))
            try:
                limit = int(body.get("limit") or 0)
            except (TypeError, ValueError):
                raise ApiError("limit must be an integer")
            if limit > 0:
                total = len(result.get("changes") or [])
                result["total_changes"] = total
                result["truncated"] = total > limit
                result["changes"] = (result.get("changes") or [])[:limit]
            return 200, result
        if path == "/api/export" and method == "POST":
            if body is None:
                body = {}
            if not isinstance(body, dict):
                raise ApiError("export body must be a JSON object")
            job_id = body.get("job_id")
            if not isinstance(job_id, str) or not job_id:
                raise ApiError("job_id must be a non-empty string")
            job = self.get_job(job_id)
            if job.get("status") != "done" or not job.get("result"):
                raise ApiError("scan job is not finished yet")
            entries = job["result"].get("entries") or []
            fmt = str(body.get("format") or "csv").lower()
            raw_name = _clean_name(body.get("name") or "export")
            if fmt == "csv":
                directory = self._export_dir("csv")
                name = raw_name if raw_name.lower().endswith(".csv") else raw_name + ".csv"
                with _new_export(directory, name) as (_, staged):
                    rows = services.export_csv(entries, staged)
                    name, target = _publish_export(directory, name, staged)
                return 200, {"file": name, "path": target, "format": "csv", "rows": rows}
            if fmt == "snapshot":
                if raw_name.lower().endswith(".json.gz"):
                    name = raw_name
                elif raw_name.lower().endswith(".json"):
                    name = raw_name
                else:
                    name = raw_name + ".json"
                directory = self._export_dir("snapshot")
                snapshot = Snapshot(
                    captured=job["result"].get("captured") or now_iso(),
                    source=job["result"]["world"]["path"],
                    world_name=job["result"]["world"]["name"],
                    entries=entries,
                    meta={
                        "gui": True,
                        "world": job["result"]["world"]["name"],
                        **services.scan_metadata(job["result"]),
                    },
                )
                with _new_export(directory, name) as (_, staged):
                    snapshot.save(staged)
                    name, target = _publish_export(directory, name, staged)
                return 200, {
                    "file": name,
                    "path": target,
                    "format": "snapshot",
                    "summary": self._add_snapshot(target),
                }
            raise ApiError("unknown export format: %s" % fmt)
        if path == "/api/workspace" and method == "GET":
            with self._probe_lock:
                return 200, self._prune_workspace(0, preview=True)
        if path == "/api/workspace/clean" and method == "POST":
            body = body or {}
            if not isinstance(body, dict):
                raise ApiError("clean body must be a JSON object")
            keep = body.get("keep", self.WORKSPACE_KEEP)
            try:
                keep = int(keep)
            except (TypeError, ValueError):
                raise ApiError("keep must be an integer")
            with self._probe_lock:
                return 200, self._prune_workspace(keep, revision=body.get("revision"))
        if path == "/api/download" and method == "GET":
            snapshot_path = value("path")
            if snapshot_path:
                target = services.normalize_path(snapshot_path)
                with self._snapshot_lock:
                    allowed = target in self._snapshots
                    cached_revision = self._snapshot_stat.get(target)
                if not allowed and not self._is_export_path(target):
                    raise ApiError("file is not registered or inside an export directory", 403)
                if not os.path.isfile(target):
                    raise ApiError("file not found", 404)
                revision = value("revision") or cached_revision
                if revision and revision != self._revision(target):
                    raise ApiError("Snapshot changed. Refresh before downloading.", 409)
                return 200, ("file", target, revision)
            name = value("name")
            if not name or os.path.basename(name) != name:
                raise ApiError("invalid file name")
            target = os.path.join(self.workspace, name)
            if not os.path.isfile(target):
                raise ApiError("file not found", 404)
            with self._snapshot_lock:
                cached_revision = self._snapshot_stat.get(services.normalize_path(target))
            return 200, ("file", target, value("revision") or cached_revision)
        if path == "/api/probe/find" and method == "GET":
            refresh = str(value("refresh") or "").lower() in ("1", "true", "yes")
            return 200, {"games": find_games(force=refresh)}
        if path == "/api/probe/connect" and method == "POST":
            if body is None:
                body = {}
            if not isinstance(body, dict):
                raise ApiError("connect body must be a JSON object")
            return 200, self.connect_live(body)
        if path == "/api/probe/state" and method == "GET":
            return 200, self.live_state()
        if path == "/api/probe/stop" and method == "POST":
            return 200, self.stop_live()
        if path == "/api/probe/save" and method == "POST":
            if body is not None and not isinstance(body, dict):
                raise ApiError("save body must be a JSON object")
            return 200, self.save_live_snapshot((body or {}).get("frame_id"))
        if path == "/api/probe/chunk" and method == "POST":
            if body is None:
                body = {}
            if not isinstance(body, dict):
                raise ApiError("chunk body must be a JSON object")
            return 200, self.live_inspect("chunk", body)
        if path == "/api/probe/te" and method == "POST":
            if body is None:
                body = {}
            if not isinstance(body, dict):
                raise ApiError("te body must be a JSON object")
            return 200, self.live_inspect("te", body)
        raise ApiError("not found: %s" % path, 404)


def _clean_name(name: str) -> str:
    cleaned = os.path.basename(str(name or "")).strip()
    if not cleaned or cleaned in (".", ".."):
        cleaned = "export-%s" % datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    if any(char in cleaned for char in '<>:"/\\|?*') or any(
        ord(char) < 32 for char in cleaned
    ):
        raise ApiError("file name contains invalid characters")
    return cleaned


def _export_candidates(workspace: str, name: str):
    validate_output_name(workspace)
    validate_output_name(name)
    config_module.guard_output_directory(workspace)
    if inside_world(workspace):
        raise ApiError("Choose an export directory outside Minecraft worlds")
    if name.lower().endswith(".json.gz"):
        stem, ext = name[:-8], ".json.gz"
    else:
        stem, ext = os.path.splitext(name)
    # Never let a first export create the settings file, even before a user
    # has saved any preferences.
    config = config_module.comparison_path(config_module.config_path())
    counter = 0
    while True:
        candidate = name if not counter else "%s-%d%s" % (stem, counter, ext)
        counter += 1
        path = os.path.join(workspace, candidate)
        if os.path.lexists(path):
            continue
        identity = config_module.comparison_path(path)
        if identity != config and identity not in config.parents:
            yield candidate, path


@contextmanager
def _new_export(workspace: str, name: str):
    """Stage privately. The visible name is only a hint until _publish_export."""
    candidate, _ = next(_export_candidates(workspace, name))
    suffix = ".tmp.gz" if name.lower().endswith(".gz") else ".tmp"
    fd, staged = tempfile.mkstemp(prefix=".gtnh-export-", suffix=suffix, dir=workspace)
    os.close(fd)
    try:
        yield candidate, staged
    finally:
        try:
            if os.path.lexists(staged):
                ensure_output_target(staged).unlink()
        except (OSError, ValueError):
            # A failed cleanup must not turn a committed job into an error,
            # nor delete a protected file left by another process.
            pass


def _publish_export(workspace: str, name: str, staged: str):
    """Atomically claim a free name without replacing a competing writer."""
    ensure_output_target(staged)
    for candidate, path in _export_candidates(workspace, name):
        try:
            if os.name == "nt":
                # Windows rename refuses to replace any existing destination.
                os.rename(staged, path)
            else:
                # On POSIX rename can overwrite an existing file. A same-directory
                # hard link publishes the completed file exclusively instead.
                os.link(staged, path)
            return candidate, path
        except FileExistsError:
            continue


def _snapshot_meta(body: dict, result: dict) -> dict:
    meta = {
        "gui": True,
        "world": result["world"]["name"],
        "dims": result.get("dims") or [],
        "mte": body.get("mte") or None,
        "where": _as_list(body.get("where")),
    }
    # Provenance: which pack the scan ran under, so a later diff can tell a real
    # machine change from a profile change.
    meta.update(services.scan_metadata(result))
    return meta


def _filter_list(value):
    result = []
    for item in _as_list(value):
        # A comma inside a quoted comparison value belongs to the value.
        for part in re.findall(r"""(?:[^,\n"']|"[^"]*"|'[^']*'|["'])+""", str(item)):
            if part.strip():
                result.append(part.strip())
    return result


def _int_value(value, default, name, required=False, **bounds):
    if value is None or value == "":
        if required:
            raise ApiError("%s is required" % name)
        return default
    try:
        return probe_integer(value, name, **bounds)
    except ValueError as exc:
        raise ApiError(str(exc))


def _unlink(path):
    try:
        os.unlink(path)
    except OSError:
        pass


def _cleanup_later(paths, delay=2.0):
    """Windows keeps agent files open briefly; retry the delete once after stop."""
    def cleanup():
        for path in paths:
            _unlink(path)

    timer = threading.Timer(delay, cleanup)
    timer.daemon = True
    timer.start()


class LiveSession:
    MAX_INTERVAL = 5000

    def __init__(self, server, pid, world=None, machine=None, dims=None,
                 max_machines=500, interval=1000, include_fallback=False,
                 where=None, until=None, changes=False, min_delta=0, profile=None):
        self.server = server
        self.pid = pid
        self.world = world
        self.world_name = ""
        self.dim_labels = {}
        if world:
            try:
                world_source = open_world(world)
                self.world_name = world_source.name
                folders = list(world_source.dims().keys())
                self.dim_labels = {
                    dimension_id_of(folder): folder
                    for folder in folders
                    if dimension_id_of(folder) is not None
                }
                if "overworld" in folders:
                    self.dim_labels[0] = "overworld"
            except (WorldError, OSError):
                pass
        self.include_fallback = include_fallback or selects_all(machine)
        self.where = _filter_list(where)
        self.until = _filter_list(until)
        self.changes = changes
        self.min_delta = min_delta
        self.stop_event = threading.Event()
        self._stopping = False
        self._agent_ended = False
        self._failure_stop_requested = False
        self._previous_partial = False
        self._stop_lock = threading.Lock()
        self.lock = threading.Lock()
        self.status = "connecting"
        self.previous_status = None
        self.error = None
        self.tick = None
        self.entries = []
        self.sample_meta = {}
        self.frame = None
        self.displayed_frame = None
        self.changes_list = []
        self.alert = None
        self.samples = 0
        interval = max(100, min(self.MAX_INTERVAL, int(interval or 1000)))
        self.interval = interval
        self.out = os.path.join(
            server.workspace, "probe-%d-%d.jsonl" % (pid, time.time_ns())
        )
        self.stop_path = session_stop_path(pid)
        clear_stop_flag(pid)
        args = probe_paths(self.out, self.stop_path) + ";interval=%d" % interval
        # The JVM filter and decoder must share the same profile until reconnect,
        # including when a one-shot inspection temporarily suspends the watch.
        self.profile = profile
        self.machine = agent_filter(machine, profile)
        self.machine_selector = machine
        self.max_machines = max(1, int(max_machines or 500))
        # An explicit machine filter means "show me this one", so the agent must
        # not pre-filter it away; otherwise default to multiblocks only, before
        # the agent's per-sample budget is consumed by pipes and hatches.
        self.multiblocks_only = multiblocks_only(machine, self.include_fallback)
        if self.machine:
            args += ";filter=" + self.machine
        elif self.multiblocks_only:
            args += ";mbonly=true"
        dim_ids = []
        for dim in _filter_list(dims):
            dim_id = dimension_id_of(dim)
            if dim_id is not None:
                dim_ids.append(dim_id)
        if dim_ids:
            args += ";dim=" + ",".join(str(value) for value in dim_ids)
        self.dim_ids = dim_ids
        args += ";max=%d" % self.max_machines
        self._attach_error = None
        self.thread = None
        try:
            attach_agent(pid, args, java=config_module.get_value("java"))
        except AttachError as exc:
            self._attach_error = str(exc)
            self.status = "error"
            self.error = str(exc)
            _unlink(self.stop_path)
            return
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _process(self, sample, rules, until_rules, previous):
        status = sample.get("status")
        if status == "incomplete_sample":
            # Hand off to the same stop/acknowledgement path as decoder errors.
            raise ValueError("probe returned an incomplete sample")
        if status == "error":
            with self.lock:
                self.previous_status = self.status
                self.status = "error"
                self.error = sample.get("message") or "live probe failed"
            return False
        if status == "no-server":
            previous[0] = []
            self._previous_partial = True
            with self.lock:
                self.previous_status = self.status
                self.status = "no-server"
            return True
        if status in ("done", "stopped"):
            with self.lock:
                self.previous_status = self.status
                self.status = "stopped"
            return False
        machines = sample.get("machines")
        if machines is None:
            return True
        entries = [
            machine_to_entry(machine, dim_labels=self.dim_labels) for machine in machines
        ]
        candidates = live_candidates(entries, self.machine_selector, self.include_fallback, self.profile)
        entries = filter_entries(candidates, rules)
        metadata = services.live_metadata(
            sample=sample, dims=self.dim_ids, machine=self.machine_selector, where=self.where,
            until=self.until, include_fallback=self.include_fallback,
            max_machines=self.max_machines, candidates=candidates, entries=entries,
            pid=self.pid, world=self.world_name or None, role="watch",
        )
        changes = []
        if self.changes and "incomplete_sample" not in metadata["scope"]["reasons"]:
            partial = metadata["scope"]["status"] != "complete"
            observed = valid_matches(candidates, entries) if partial else entries
            changes = diff_entries(previous[0], observed, common_only=partial or self._previous_partial)
            changes = filter_changes(changes, min_delta=self.min_delta)
            previous[0] = observed
            self._previous_partial = partial
        matched = (
            [entry for entry in entries if matches(entry, until_rules)]
            if until_rules
            else []
        )
        matched = valid_matches(candidates, matched)
        with self.lock:
            self.previous_status = self.status
            self.status = "running"
            self.tick = sample.get("tick")
            self.entries = entries
            self.sample_meta = metadata
            self.frame = _LiveFrame(_job_id(), Snapshot(
                source="live:%d" % self.pid, world_name=self.world_name or "live",
                entries=entries, meta={"gui": True, **metadata},
            )) if entries else None
            self.changes_list = changes
            self.samples += 1
            # Retain the latest hit so slower clients cannot miss a one-frame pulse.
            if matched:
                self.alert = {
                    "sample": self.samples,
                    "tick": self.tick,
                    "count": len(matched),
                    "machines": [
                        {
                            "dim": entry.get("dim"),
                            "pos": entry.get("pos"),
                            "machine": entry.get("machine"),
                            "values": {field: resolve_field(entry, field) for field, _, _ in until_rules},
                        }
                        for entry in matched[:20]
                    ],
                }
        return True

    def _run(self):
        set_active_profile(self.profile)
        previous = [[]]
        try:
            rules = parse_filters(self.where)
            until_rules = parse_filters(self.until)
            offset = 0
            while True:
                # A stop can be acknowledged between polls. Consume the final
                # complete lines before the caller removes the session files.
                stopping = self.stop_event.is_set()
                exited = not stopping and not process_alive(self.pid)
                try:
                    samples, offset = read_complete(self.out, offset, final=exited, session=self.stop_path.name)
                except OSError:
                    samples = []
                for sample in samples:
                    if not self._process(sample, rules, until_rules, previous):
                        return
                if exited:
                    with self.lock:
                        self.previous_status = self.status
                        self.status = "lost"
                        self.error = "game process exited"
                    break
                if stopping:
                    break
                self.stop_event.wait(0.2)
        except Exception as exc:  # noqa: BLE001 - shown to the UI
            with self.lock:
                self.previous_status = self.status
                self.error = str(exc)
                self.status = "error"
                self._stopping = True
            self._stop_after_error()

    def _stop_after_error(self):
        """A failed consumer still owns its sampler until the JVM acknowledges."""
        original = self.error
        while not self.stop_event.is_set():
            try:
                with self._stop_lock:
                    if self.stop_event.is_set():
                        return
                    confirmed = not process_alive(self.pid)
                    if not confirmed:
                        if self._failure_stop_requested:
                            confirmed = stop_acknowledged(self.stop_path, self.out)
                        else:
                            confirmed = stop_session(self.stop_path, self.out, timeout=0)
                            self._failure_stop_requested = True
                    if confirmed:
                        self._agent_ended = True
                        with self.lock:
                            self._stopping = False
                        _cleanup_later([self.out, self.out + ".log"])
                        return
            except OSError as exc:
                with self.lock:
                    self.error = "%s (stop: %s)" % (original, exc)
            self.stop_event.wait(0.25)

    def can_resume(self):
        with self.lock:
            return (not self._stopping and not self.stop_event.is_set()
                    and self.status in ("connecting", "running", "no-server"))

    def stop(self):
        with self.lock:
            self._stopping = True
            finished = self.status == "stopped" or self._attach_error is not None
        try:
            with self._stop_lock:
                confirmed = self._agent_ended or finished or not process_alive(self.pid)
                if not confirmed:
                    # A stop requested by the failed reader may already have
                    # been consumed. Do not recreate its flag after acknowledgement.
                    confirmed = (stop_acknowledged(self.stop_path, self.out) if self._failure_stop_requested
                                 else stop_session(self.stop_path, self.out))
                self.stop_event.set()
        except OSError as exc:
            # Keep reading while the user retries a failed stop request.
            with self.lock:
                self._stopping = False
            raise ApiError("cannot request probe stop: %s" % exc, 500) from exc
        if self.thread is not None:
            self.thread.join(timeout=3)
        with self.lock:
            self.previous_status = self.status
            self.status = "stopping"
        if confirmed:
            self.finish_stop()

    def finish_stop(self):
        with self.lock:
            self._stopping = False
            self.status = "stopped"
        cleanup_paths = [self.out, self.out + ".log"]
        for path in cleanup_paths:
            _unlink(path)
        _cleanup_later(cleanup_paths)

    def state(self):
        with self.lock:
            self.displayed_frame = self.frame
            return {
                "status": "stopping" if self._stopping else self.status,
                "frame_id": self.frame.id if self.frame else None,
                "previous_status": self.previous_status,
                "pid": self.pid,
                "world": self.world_name,
                "tick": self.tick,
                "entries": list(self.entries),
                "changes": list(self.changes_list),
                "alert": self.alert,
                "samples": self.samples,
                "error": self.error,
                "attach_error": getattr(self, "_attach_error", None),
                "changes_enabled": bool(self.changes),
                "min_delta": self.min_delta,
                "until": list(self.until),
                "where": list(self.where),
                "scope": self.sample_meta.get("scope"),
                "watch": {
                    "profile": self.profile.pack if self.profile else "auto",
                    "pid": self.pid, "world": self.world, "machine": self.machine_selector,
                    "dims": self.dim_ids, "max": self.max_machines, "interval": self.interval,
                    "all": self.include_fallback, "changes": self.changes,
                    "where": list(self.where), "until": list(self.until),
                    "min_delta": self.min_delta,
                },
            }


def _browser_numbers(value):
    return wire_numbers(value, safe_integers=True,
                        integer_roots=("entry", "changes", "meta_diff", "raw", "result", "entries",
                                       "report", "fields", "inventory", "alert"))


class _GuiHandler(BaseHTTPRequestHandler):
    server_version = "gtnh-save-inspector-gui"
    gui = None

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_OPTIONS(self):
        self._send_json({"ok": True})

    def log_message(self, fmt, *args):  # keep the console quiet
        return

    def _authorized(self, query):
        supplied = (query.get("token") or [""])[0] or self.headers.get("X-GTNH-Token", "")
        return secrets.compare_digest(str(supplied), str(self.gui.token))

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ApiError("invalid JSON body")

    def _host_allowed(self):
        if self.gui.host not in ("127.0.0.1", "localhost", "::1"):
            return True  # user explicitly opted into another bind address
        host = (self.headers.get("Host") or "").lower()
        port = self.gui.port
        return host in {
            "127.0.0.1:%d" % port,
            "localhost:%d" % port,
            "[::1]:%d" % port,
        }

    def _send_text(self, text, status=200):
        body = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _dispatch(self, method):
        parsed = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(parsed.query)
        try:
            if not self._host_allowed():
                self._send_json({"error": "invalid Host header"}, 403)
                return
            if parsed.path.startswith("/api/"):
                if not self._authorized(query):
                    self._send_json({"error": "forbidden"}, 403)
                    return
                body = self._read_json() if method == "POST" else None
                status, payload = self.gui.handle_api(method, parsed.path, query, body)
                if status == 200 and isinstance(payload, tuple) and payload[0] == "file":
                    self._send_file(payload[1], payload[2])
                    return
                self._send_json(payload, status)
                return
            self._send_static(parsed.path, query)
        except ApiError as exc:
            self._send_json({"error": str(exc)}, exc.status)
        except ValueError as exc:
            self._send_json({"error": str(exc)}, 400)
        except Exception as exc:  # noqa: BLE001 - API surface
            self._send_json({"error": str(exc)}, 500)

    def _send_json(self, payload, status=200):
        if status == 204:
            self.send_response(204)
            self.end_headers()
            return
        body = json.dumps(_browser_numbers(payload), ensure_ascii=False, allow_nan=False, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, revision=None):
        try:
            handle = open(path, "rb")
        except OSError:
            self._send_json({"error": "file not found"}, 404)
            return
        try:
            stat = os.fstat(handle.fileno())
            if revision and revision != self.gui._revision(path, stat):
                handle.close()
                self._send_json({"error": "Snapshot changed. Refresh before downloading."}, 409)
                return
            size = stat.st_size
        except OSError:
            handle.close()
            self._send_json({"error": "file not found"}, 404)
            return
        filename = os.path.basename(path)
        ascii_name = "".join(
            char if char.isascii() and char.isprintable() and char not in '"\\;' else "_"
            for char in filename
        ) or "download"
        encoded = urllib.parse.quote(filename)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header(
            "Content-Disposition",
            'attachment; filename="%s"; filename*=UTF-8\'\'%s' % (ascii_name, encoded),
        )
        self.send_header("Content-Length", str(size))
        self.end_headers()
        with handle:
            shutil.copyfileobj(handle, self.wfile)

    ALLOWED_STATIC = {"index.html", "app.js", "style.css", "i18n.js"}

    def _send_static(self, path, query):
        if path in ("/", "/index.html"):
            supplied = (query.get("token") or [""])[0]
            if not secrets.compare_digest(str(supplied), str(self.gui.token)):
                self._send_text(
                    "gtnh-save-inspector: open the URL printed by 'gtnh-inspect gui' "
                    "(missing or invalid token)",
                    403,
                )
                return
            path = "/index.html"
        name = urllib.parse.unquote(path.lstrip("/"))
        if name.startswith("static/"):
            name = name[len("static/"):]
        # Strict whitelist: path separators/backslashes/drive letters can never escape.
        if name == "index.html" and path != "/index.html":
            supplied = (query.get("token") or [""])[0]
            if not secrets.compare_digest(str(supplied), str(self.gui.token)):
                self._send_text("gtnh-save-inspector: invalid token", 403)
                return
        if name not in self.ALLOWED_STATIC:
            if path == "/favicon.ico":
                self._send_json({}, 204)
                return
            self._send_json({"error": "not found"}, 404)
            return
        target = STATIC_DIR / name
        if not target.is_file():
            if path == "/favicon.ico":
                self._send_json({}, 204)
                return
            self._send_json({"error": "not found"}, 404)
            return
        data = target.read_bytes()
        content_type = CONTENT_TYPES.get(
            target.suffix.lower(), mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        )
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _make_handler(gui):
    return type("GuiHandler", (_GuiHandler,), {"gui": gui})


def run_browser(server: GuiServer, open_browser: bool = True):
    """Start the server and block until Ctrl+C (browser fallback)."""
    import webbrowser

    server.start()
    try:
        print("gtnh-save-inspector GUI: %s" % server.url, flush=True)
        if open_browser:
            webbrowser.open(server.url)
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("\nstopping GUI server")
    finally:
        server.stop()


def run_native(server: GuiServer) -> bool:
    """Start the server and open a pywebview window; returns False if the window fails."""
    try:
        import webview
    except Exception:  # noqa: BLE001 - optional dependency
        return False
    try:
        server.start()
        print("gtnh-save-inspector GUI: %s" % server.url, flush=True)
        webview.create_window(
            "gtnh-save-inspector",
            server.url,
            width=1400,
            height=900,
            min_size=(1000, 650),
        )
        webview.start()
    except Exception as exc:  # noqa: BLE001 - WebView2/runtime failures
        import sys

        print("native window failed: %r" % exc, file=sys.stderr, flush=True)
        return False
    finally:
        try:
            server.stop()
        except Exception:  # noqa: BLE001 - already stopped
            pass
    return True
