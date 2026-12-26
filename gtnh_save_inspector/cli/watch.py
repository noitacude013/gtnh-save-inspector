"""Bounded output streams and verdicts for a single probe watch."""

from __future__ import annotations

import json
from pathlib import Path

from ..core.snapshot import machine_id
from ..filters import resolve_field
from .protocol import EXIT_CODES, _error, _json_text, _safe_payload, _write_report


class WatchOutput:
    """Keep only the first JSON frame until we know whether an array is needed."""

    def __init__(self, args):
        self.args = args
        self.history = None
        self.prefix = b""
        self.first = None
        self.array = False

    def __enter__(self):
        if self.args.history:
            path = Path(self.args.history).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.history = path.open("a+b")
            try:
                # An earlier writer may have omitted the trailing newline.
                if self.history.tell():
                    self.history.seek(-1, 2)
                    if self.history.read(1) != b"\n":
                        self.prefix = b"\n"
            except BaseException:
                self.history.close()
                raise
        return self

    def append(self, frame):
        line = json.dumps(_safe_payload(self.args, frame), ensure_ascii=False,
                          allow_nan=False, separators=(",", ":"), default=str)
        self.history.write(self.prefix + line.encode("utf-8") + b"\n")
        self.history.flush()
        self.prefix = b""

    def emit(self, frame):
        line = _json_text(self.args, frame)
        if self.args.jsonl:
            print(line, flush=True)
        elif self.array:
            print("," + line, end="", flush=True)
        elif self.first is None:
            self.first = line
        else:
            print("[" + self.first + "," + line, end="", flush=True)
            self.array = True
            self.first = None

    def __exit__(self, *exc):
        try:
            if self.array:
                print("]")
            elif self.first is not None:
                print(self.first)
        finally:
            if self.history:
                self.history.close()


def evidence(entries, rules):
    """Include each tested value even if --fields hides it in the display."""
    return [
        {
            "dim": entry["dim"], "pos": entry["pos"], "machine": entry["machine"],
            "values": {field: resolve_field(entry, field) for field, _, _ in rules},
        }
        for entry in entries
    ]


def change_fields(entry, names):
    """Diff a selected path as a value so numeric thresholds work on nested fields."""
    source = {"fields": entry.get("fields", {})}
    fields = {name: resolve_field(source, name) for name in names}
    mid = machine_id(entry)
    if mid is not None:
        fields["mID"] = mid
    return dict(entry, fields=fields)


class WatchResult:
    """An existential match needs one witness. A miss needs a complete window."""

    def __init__(self, args, session):
        self.args = args
        self.session = session
        self.samples = 0
        self.with_targets = 0
        self.all_unloaded = True
        self.partial = 0
        self.reasons = set()
        self.scope = None
        self.agent_status = None
        self.interrupted = False
        self.match_count = 0
        self.evidence = {}

    def note_status(self, status):
        self.agent_status = status
        if status == "incomplete_sample" or (status == "no-server" and self.samples):
            # A later valid observation must not hide a gap in the window.
            # Only machine frames contribute to samples and partial_samples.
            self.reasons.add("incomplete_sample")
            self.interrupted = True
            if self.scope is not None:
                self.annotate_scope(self.scope)

    def annotate_scope(self, scope):
        """Keep a gap visible in saved evidence after the server recovers."""
        if self.interrupted:
            scope["status"] = "partial"
            if "incomplete_sample" not in scope["reasons"]:
                scope["reasons"].append("incomplete_sample")

    def observe(self, scope, entries, matched, rules):
        self.scope = scope
        self.agent_status = None
        self.samples += 1
        self.with_targets += bool(entries)
        if not scope.get("missing_dims") or set(scope["dims"]) != set(scope["missing_dims"]):
            self.all_unloaded = False
        self.match_count = len(matched)
        if scope["status"] != "complete":
            self.partial += 1
            self.reasons.update(scope.get("reasons") or ["incomplete_scope"])
        self.annotate_scope(scope)
        if rules and self.args.report and entries:
            self.evidence.update(
                tick=scope["tick"], time=scope["time"],
                machines=evidence(matched or entries, rules),
            )

    def _verdict(self, end):
        args = self.args
        if end in ("agent_error", "attach_failed"):
            return "ERROR", end
        if end == "matched":
            return "PASS", end
        if not args.require_match:
            if "incomplete_sample" in self.reasons:
                return "INCONCLUSIVE", "incomplete_sample"
            if "identity_conflict" in self.reasons:
                return "INCONCLUSIVE", "identity_conflict"
            if "invalid_fields" in self.reasons:
                return "INCONCLUSIVE", "invalid_fields"
            if end == "process_exit" or not self.samples or self.samples < args.samples:
                return "FAIL", end
            return "PASS", end
        if end not in ("timeout", "samples_exhausted"):
            return "INCONCLUSIVE", end
        if not self.samples or self.samples < args.samples or self.agent_status == "no-server":
            return "INCONCLUSIVE", end
        if self.all_unloaded and not self.with_targets and self.reasons == {"missing_dims"}:
            return "INCONCLUSIVE", "no_target"
        if self.reasons:
            for reason in ("incomplete_sample", "identity_conflict", "invalid_fields", "missing_dims",
                           "duplicate_positions", "invalid_positions", "sample_limit", "missing_fields"):
                if reason in self.reasons:
                    return "INCONCLUSIVE", reason
            return "INCONCLUSIVE", "incomplete_scope"
        if not self.with_targets:
            return "INCONCLUSIVE", "no_target"
        return "FAIL", end

    def finish(self, end, message=None):
        args = self.args
        status, reason = self._verdict(end)
        code = EXIT_CODES[status]
        if code and not message:
            if reason == "process_exit":
                message = "game process exited after %d sample(s)" % self.samples
            elif end == "timeout" and not self.samples:
                message = "probe timed out without receiving a sample"
            elif end == "timeout" and self.samples < args.samples:
                message = "probe timed out after %d of %d requested samples" % (
                    self.samples, args.samples)
            elif reason == "incomplete_sample":
                message = "probe did not read the entire sample"
            elif reason == "identity_conflict":
                message = "conflicting live machine IDs; check the selected --profile"
            elif reason == "invalid_fields":
                message = "the probe could not read all live values"
            elif reason in ("stopped_or_superseded", "agent_done", "interrupted"):
                message = "probe ended early after %d sample(s): %s" % (self.samples, reason)
            elif status == "FAIL":
                message = "--until condition not met after %d sample(s)" % self.samples
            else:
                message = "insufficient evidence for --until (%s)" % reason
        if args.report:
            payload = {
                "status": status, "reason": reason, "exit_code": code,
                "source": "live:%d" % args.pid, "session": self.session,
                "expectations": {
                    "until": args.until or [], "require_match": args.require_match,
                    "machine": args.machine, "dims": args.dim or [], "where": args.where or [],
                    "include_fallback": args.all,
                    "samples": args.samples, "timeout": args.timeout,
                    "interval_ms": max(100, args.interval), "max_machines": args.max or 500,
                },
                "observations": {
                    "termination": end, "agent_status": self.agent_status,
                    "samples": self.samples, "samples_with_targets": self.with_targets,
                    "tick": (self.scope or {}).get("tick"), "time": (self.scope or {}).get("time"),
                    "partial_samples": self.partial, "partial_reasons": sorted(self.reasons),
                    "matched": bool(self.match_count) if args.until else None,
                    "match_count": self.match_count,
                },
                "scope": self.scope, "evidence": self.evidence,
            }
            if message:
                payload["error" if status == "ERROR" else "message"] = message
            _write_report(args, payload)
        if code:
            return _error(args, message, code, reason=reason)
        if args.json and not self.samples:
            print("[]")
        return code
