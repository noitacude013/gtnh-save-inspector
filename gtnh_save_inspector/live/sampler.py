"""Reading probe output files (JSON lines produced by the agent)."""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Callable, Iterator, Optional

from ..core.snapshot import json_read_options


def _damaged_record(line, session):
    # The agent puts the session tag first. Only attribute damaged bytes to
    # their known owner; a shared output may also contain unrelated writers.
    if session is not None:
        tag = re.match(rb'\s*\{\s*"_session"\s*:\s*"([^"]+)"', line)
        if tag and tag[1] == session.encode("utf8"):
            return {"status": "incomplete_sample"}
    return None


def _records(path, offset, final, session, *, deadline_reached=False, limit=None):
    """Stream one poll's backlog, including offsets for skipped records."""
    options = json_read_options(path)
    with Path(path).open("rb") as handle:
        # A busy writer must not prevent the next timeout/liveness check.
        end = handle.seek(0, 2)
        if limit is not None:
            end = min(end, limit)
        handle.seek(offset)
        while offset < end:
            line = handle.readline(end - offset)
            if not line:
                break
            if not final and not line.endswith(b"\n"):
                # Keep the old offset for a normal poll; the writer may still
                # be active. A partial frame at the deadline is not a miss.
                if deadline_reached:
                    yield offset, _damaged_record(line, session)
                break
            offset += len(line)
            try:
                # Never let a repeated key, non-finite number or lossy
                # conversion become a hit before snapshot validation runs.
                sample = json.loads(line, **options)
            except (ValueError, RecursionError):
                yield offset, _damaged_record(line, session)
                continue
            if not isinstance(sample, dict) or (
                session is not None and sample.pop("_session", None) != session
            ):
                sample = None
            yield offset, sample


def read_complete(path, offset=0, final=False, *, session=None):
    """Offsets are byte positions. Retry partial records on the next poll."""
    samples = []
    for next_offset, sample in _records(path, offset, final, session):
        offset = next_offset
        if sample is not None:
            samples.append(sample)
    return samples, offset


def read_samples(path, *, offset=0, session=None) -> list:
    return read_complete(path, offset, final=True, session=session)[0]


def machine_samples(samples) -> list:
    return [sample for sample in samples if "machines" in sample]


def follow_samples(
    path,
    max_machine_samples: int = 0,
    timeout_s: float = 0.0,
    *,
    offset: int = 0,
    session=None,
    is_alive: Optional[Callable[[], bool]] = None,
    on_deadline: Optional[Callable[[], None]] = None,
) -> Iterator[dict]:
    """Drain the final records before reporting that the target JVM exited."""
    target = Path(path)
    deadline = time.monotonic() + timeout_s if timeout_s else None
    cutoff_ms = (time.time() + timeout_s) * 1000 if timeout_s else None
    # A caller can spend longer than the remaining watch window saving one
    # frame. Freeze a byte boundary even while the generator is suspended.
    boundary = None

    def freeze():
        nonlocal boundary
        try:
            boundary = target.stat().st_size
        except OSError:
            boundary = 0
        if on_deadline is not None:
            try:
                on_deadline()
            except OSError:
                # The CLI retries on its normal cleanup path, where an
                # unwritable stop flag can be reported to the caller.
                pass

    timer = None
    if deadline is not None and timeout_s < threading.TIMEOUT_MAX:
        timer = threading.Timer(max(0, deadline - time.monotonic()), freeze)
        timer.daemon = True
        timer.start()
    try:
        yield from _follow(target, max_machine_samples, offset, session, is_alive,
                           deadline, cutoff_ms, timeout_s * 1000, lambda: boundary)
    finally:
        if timer is not None:
            timer.cancel()
            timer.join()


def _follow(target, max_machine_samples, offset, session, is_alive, deadline, cutoff_ms,
            window_ms, boundary):
    seen_machines = 0
    first_stamp = None
    last_elapsed = None
    while True:
        exited = is_alive is not None and not is_alive()
        limit = boundary()
        closing = limit is not None or (deadline is not None and time.monotonic() >= deadline)
        if target.is_file():
            for next_offset, sample in _records(target, offset, exited and not closing, session,
                                                deadline_reached=closing, limit=limit):
                offset = next_offset
                if sample is None:
                    continue
                # The timer can itself be delayed by scheduling. Agent times
                # are epoch milliseconds on the same host as the reader.
                stamp = sample.get("time")
                if closing and type(stamp) is int and stamp > cutoff_ms:
                    return
                # A slow attach helper can leave multiple records queued before
                # this generator starts. Protocol 18 uses the agent's monotonic
                # elapsed time. Older agents provide only host timestamps.
                elapsed = sample.get("elapsedMs")
                if window_ms and sample.get("status") not in ("stopped", "done"):
                    if first_stamp is None and type(stamp) is int:
                        first_stamp = stamp
                    if type(elapsed) is int:
                        if elapsed > window_ms:
                            return
                    elif type(stamp) is int and stamp - first_stamp > window_ms:
                        return
                # Only machine frames advance the session's monotonic clock.
                # Keep the high-water mark after a replay. Wall time and tick
                # can repeat legitimately, especially with older agents.
                if "machines" in sample and type(elapsed) is int and elapsed >= 0:
                    if last_elapsed is not None and elapsed <= last_elapsed:
                        sample = dict(sample, machines=[], protocolConflict=True)
                    else:
                        last_elapsed = elapsed
                yield sample
                if "machines" in sample:
                    seen_machines += 1
                    if max_machine_samples and seen_machines >= max_machine_samples:
                        return
                if sample.get("status") in ("stopped", "done"):
                    return
        if exited:
            raise ProcessLookupError("game process exited")
        if closing:
            return
        wait = 0.2 if deadline is None else min(0.2, deadline - time.monotonic())
        if wait > 0:
            time.sleep(wait)
