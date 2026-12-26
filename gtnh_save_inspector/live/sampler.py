"""Reading probe output files (JSON lines produced by the agent)."""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Callable, Iterator, Optional


def _damaged_record(line, session):
    # Agent15 puts the session tag first. Only attribute damaged bytes to
    # their known owner; a shared output may also contain unrelated writers.
    if session is not None:
        tag = re.match(rb'\s*\{\s*"_session"\s*:\s*"([^"]+)"', line)
        if tag and tag[1] == session.encode("utf8"):
            return {"status": "incomplete_sample"}
    return None


def _records(path, offset, final, session, *, deadline_reached=False):
    """Stream one poll's backlog, including offsets for skipped records."""
    with Path(path).open("rb") as handle:
        # A busy writer must not prevent the next timeout/liveness check.
        end = handle.seek(0, 2)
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
                sample = json.loads(line)
            except (UnicodeDecodeError, json.JSONDecodeError):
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
) -> Iterator[dict]:
    """Drain the final records before reporting that the target JVM exited."""
    deadline = time.monotonic() + timeout_s if timeout_s else None
    seen_machines = 0
    target = Path(path)
    while True:
        exited = is_alive is not None and not is_alive()
        closing = deadline is not None and time.monotonic() >= deadline
        if target.is_file():
            for next_offset, sample in _records(target, offset, exited, session, deadline_reached=closing):
                offset = next_offset
                if sample is None:
                    continue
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
