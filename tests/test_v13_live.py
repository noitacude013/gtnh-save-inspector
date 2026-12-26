"""Isolated probe contract tests. No running game, attach tools or JDK needed."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from gtnh_save_inspector import live
from gtnh_save_inspector.cli import main as cli
from gtnh_save_inspector.live import sampler


def sample(tick, *progress):
    return {
        "tick": tick, "time": 1000 + tick, "count": len(progress),
        "machines": [
            {"class": "MTEUnknown", "dim": 180, "x": i, "y": 65, "z": 8,
             "fields": {"mProgress": value, "mUpdate": 1}}
            for i, value in enumerate(progress)
        ],
    }


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def lines(text):
    return [json.loads(line) for line in text.splitlines()]


class LiveContractTest(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory())).resolve()
        stack.enter_context(mock.patch.dict(os.environ, {
            "GTNH_INSPECTOR_CONFIG": str(self.root / "config.json"),
            "GTNH_INSPECTOR_PLUGINS": "",
        }))
        stack.enter_context(mock.patch.object(tempfile, "tempdir", str(self.root)))
        self.raw = self.root / "raw.jsonl"
        self.history = self.root / "历史.jsonl"
        self.report = self.root / "report.json"
        self.snapshot = self.root / "snapshot.json"
        self.records = []
        stack.enter_context(mock.patch.object(live, "attach_agent", self.emit))
        self.stop = stack.enter_context(mock.patch.object(cli, "stop_session", return_value=True))
        self.alive = stack.enter_context(mock.patch.object(cli, "process_alive", return_value=True))

    def emit(self, pid, options, java=None):
        keys = dict(pair.split("=", 1) for pair in options.split(";"))
        with open(keys["out"], "a", encoding="utf-8") as handle:
            for row in self.records:
                handle.write(json.dumps({"_session": Path(keys["stop"]).name, **row}) + "\n")

    def invoke(self, *args):
        with contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            rc = cli.main(["probe", args[0], "--pid", str(os.getpid()), *map(str, args[1:])])
        return rc, out.getvalue(), err.getvalue()

    def watch(self, *opts):
        args = ["watch", "--all"]
        supplied = {str(token).partition("=")[0] for token in opts}
        for flag, default in (("--out", self.raw), ("--timeout", "0.02"), ("--report", self.report)):
            if flag not in supplied:
                args.extend((flag, default))
        return self.invoke(*args, *opts)

    def assert_verdict(self, status, reason, code):
        result = read(self.report)
        self.assertEqual(result["command"], "probe watch")
        self.assertEqual((result["status"], result["reason"], result["exit_code"]),
                         (status, reason, code))
        return result

    def test_watch_trigger_is_in_jsonl_history_snapshot_and_report(self):
        self.history.write_text('{"old":true}', encoding="utf-8")
        self.records = [sample(10, 2, 0), sample(11, 2, 6), sample(12, 9, 9)]
        rc, stdout, err = self.watch(
            "--where", "raw.mProgress>=2", "--until", "raw.mProgress>5",
            "--until", "raw.mUpdate=1", "--require-match", "--samples", 3,
            "--fields", "other", "--save", self.snapshot, "--history", self.history, "--jsonl",
        )
        self.assertEqual((rc, err), (0, ""))
        first, trigger = lines(stdout)
        self.assertFalse(first["matched"])
        self.assertEqual(len(first["machines"]), 1)
        self.assertTrue(trigger["matched"])
        self.assertEqual((trigger["tick"], trigger["time"]), (11, 1011))
        self.assertEqual(trigger["machines"][1]["fields"], {})
        self.assertEqual(trigger["matches"][0]["values"], {"raw.mProgress": 6, "raw.mUpdate": 1})
        self.assertEqual(trigger["scope"]["fields"], ["other"])
        old, before, last = lines(self.history.read_text(encoding="utf-8"))
        self.assertEqual(old, {"old": True})
        self.assertEqual(len(before["machines"]), 2)
        self.assertEqual(last["machines"][1]["fields"]["raw"]["mProgress"], 6)
        self.assertEqual(last["selection"]["match_count"], 1)
        self.assertEqual(last["scope"]["role"], "history")
        snapshot = read(self.snapshot)
        self.assertEqual(snapshot["entries"], last["machines"][1:])
        scope = snapshot["snapshot"]["meta"]["scope"]
        self.assertEqual((scope["role"], scope["tick"], scope["time"]), ("trigger", 11, 1011))
        self.assertEqual(scope["where"], ["raw.mProgress>=2"])
        self.assertEqual(scope["until"], ["raw.mProgress>5", "raw.mUpdate=1"])
        result = self.assert_verdict("PASS", "matched", 0)
        self.assertEqual(result["session"], last["session"])
        self.assertEqual(result["observations"]["samples"], 2)
        self.assertEqual(result["evidence"]["machines"], trigger["matches"])
        self.assertEqual(result["evidence"]["snapshot"], str(self.snapshot))
        self.assertEqual(result["evidence"]["history"], str(self.history))

    def test_changes_preserve_unchanged_and_trigger_frames_in_one_json_document(self):
        self.records = [sample(1, 2), sample(2, 2), sample(3, 8)]
        rc, stdout, err = self.watch(
            "--json", "--changes", "--fields", "other", "--samples", 4,
            "--until", "raw.mProgress>5", "--require-match",
        )
        self.assertEqual(rc, 0, err)
        first, steady, trigger = json.loads(stdout)
        self.assertEqual(first["changes"][0]["status"], "added")
        self.assertEqual(steady["changes"], [])
        self.assertEqual(trigger["changes"], [])
        self.assertEqual(trigger["matches"][0]["values"]["raw.mProgress"], 8)
        rc, stdout, err = self.watch("--json", "--samples", 1)
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(stdout)["tick"], 1)

    def test_history_includes_agent_rows_unrecognized_by_the_profile(self):
        self.records = [sample(1, 5)]
        rc, stdout, err = self.invoke(
            "watch", "--out", self.raw, "--samples", 1, "--jsonl", "--history", self.history,
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(stdout)["machines"], [])
        self.assertEqual(read(self.history)["machines"][0]["fields"]["raw"]["mProgress"], 5)

    def test_change_threshold_uses_values_at_nested_field_paths(self):
        self.records = [sample(1, 2), sample(2, 3), sample(3, 8)]
        rc, stdout, err = self.watch("--changes", "--fields", "raw.mProgress",
                                     "--min-delta", 3, "--samples", 3, "--jsonl")
        self.assertEqual(rc, 0, err)
        _, small, large = lines(stdout)
        self.assertEqual(small["changes"], [])
        change = large["changes"][0]["fields"]["raw.mProgress"]
        self.assertEqual((change["before"], change["after"], change["delta"]), (3, 8, 5))

    def test_safe_integers_preserve_exact_snapshot_numbers(self):
        large = (1 << 60) + 1
        self.records = [sample(6, large)]
        rc, stdout, err = self.watch(
            "--until", "raw.mProgress=%d" % large, "--require-match", "--samples", 1,
            "--safe-integers", "--history", self.history, "--save", self.snapshot, "--jsonl",
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(stdout)["matches"][0]["values"]["raw.mProgress"], str(large))
        self.assertEqual(read(self.history)["machines"][0]["fields"]["raw"]["mProgress"], str(large))
        report = self.assert_verdict("PASS", "matched", 0)
        self.assertEqual(report["evidence"]["machines"][0]["values"]["raw.mProgress"], str(large))
        self.assertEqual(read(self.snapshot)["entries"][0]["fields"]["raw"]["mProgress"], large)

    def test_probe_te_does_not_report_success_for_an_unreadable_inventory(self):
        self.records = [{"mode": "te", "inventory": {"slots": 2, "slotsUsed": None,
                                                      "itemCount": None, "incomplete": True}}]
        rc, out, err = self.invoke("te", "--dim", 180, "--pos", "1,49,1", "--json", "--timeout", 1)
        self.assertEqual(rc, 3, err)
        self.assertTrue(json.loads(out)["inventory"]["incomplete"])
        self.assertEqual(json.loads(err)["reason"], "invalid_fields")
        self.records = [{"mode": "te", "inventory": {"slots": 2, "slotsUsed": 1, "itemCount": 0}}]
        rc, _, err = self.invoke("te", "--dim", 180, "--pos", "1,49,1", "--json", "--timeout", 1)
        self.assertEqual(rc, 3, err)
        self.assertEqual(json.loads(err)["reason"], "invalid_fields")

    def test_sample_exhaustion_requires_an_explicit_assertion_to_fail(self):
        self.records = [sample(21, 4), sample(22, 5)]
        for strict in (False, True):
            rc, stdout, err = self.watch(
                "--samples", 2, "--until", "raw.mProgress>6", "--jsonl",
                *(["--require-match"] if strict else []),
            )
            self.assertEqual(rc, int(strict), err)
            self.assertEqual([row["tick"] for row in lines(stdout)], [21, 22])
            result = self.assert_verdict("FAIL" if strict else "PASS", "samples_exhausted", rc)
            self.assertFalse(result["observations"]["matched"])
            self.assertEqual(result["evidence"]["machines"][0]["values"], {"raw.mProgress": 5})
            if strict:
                self.assertEqual(json.loads(err)["reason"], "samples_exhausted")

    def test_loaded_and_missing_dimensions_require_evidence_for_negative_results(self):
        dims = ["--dim", 180, "--dim", 999]
        self.records = [dict(sample(1, 2), missingDims=[999]), sample(2, 3)]
        rc, out, err = self.watch(*dims, "--until", "raw.mProgress>5", "--require-match",
                                  "--samples", 2, "--jsonl", "--history", self.history)
        self.assertEqual(rc, 3, err)
        report = self.assert_verdict("INCONCLUSIVE", "missing_dims", 3)
        self.assertEqual(report["observations"]["partial_samples"], 1)
        self.assertEqual(lines(out)[0]["scope"]["missing_dims"], ["999"])
        self.assertEqual(lines(self.history.read_text("utf8"))[0]["scope"]["missing_dims"], ["999"])
        self.records = [dict(sample(3, 6), missingDims=[999])]
        rc, out, err = self.watch(*dims, "--until", "raw.mProgress>5", "--require-match",
                                  "--samples", 1, "--jsonl")
        self.assertEqual(rc, 0, err)
        self.assert_verdict("PASS", "matched", 0)
        self.assertTrue(lines(out)[0]["matched"])
        rc, out, err = self.invoke("dump", "--all", *dims, "--max", 1, "--json",
                                   "--save", self.snapshot, "--report", self.report)
        self.assertEqual(rc, 3, err)
        self.assertEqual(len(json.loads(out)), 1)
        self.assertEqual(read(self.report)["reason"], "missing_dims")
        scope = read(self.snapshot)["snapshot"]["meta"]["scope"]
        self.assertEqual(scope["missing_dims"], ["999"])
        self.assertIn("sample_limit", scope["reasons"])

    def test_unloaded_only_and_legacy_dimension_compatibility(self):
        self.records = [dict(sample(1), missingDims=[999])]
        code, _, err = self.invoke("dump", "--dim", 999, "--timeout", "0.02", "--json", "--report", self.report)
        self.assertEqual(code, 1, err)
        self.assertEqual(read(self.report)["reason"], "no_target")
        rc, _, err = self.watch("--dim", 999, "--samples", 1, "--jsonl")
        self.assertEqual(rc, 0, err)
        rc, _, err = self.watch("--dim", 999, "--samples", 1, "--until", "raw.mProgress>5",
                                "--require-match", "--jsonl")
        self.assertEqual(rc, 3, err)
        self.assert_verdict("INCONCLUSIVE", "no_target", 3)
        # Legacy recordings contain only machines. Never guess that an empty
        # or fully filtered dimension was not loaded from its absence there.
        self.records = [sample(2, 1)]
        rc, out, err = self.watch("--dim", 180, "--dim", 999, "--samples", 1,
                                  "--until", "raw.mProgress>5", "--require-match", "--jsonl")
        self.assertEqual(rc, 1, err)
        self.assertEqual(lines(out)[0]["scope"]["missing_dims"], [])

    def test_missed_dimension_and_count_mismatch_are_observation_gaps(self):
        for gap in ({"failedDims": [93]}, {"count": 2}):
            with self.subTest(gap=gap):
                self.records = [dict(sample(1, 2), **gap)]
                rc, stdout, stderr = self.watch("--until", "raw.mProgress>5", "--require-match",
                                                "--samples", 1, "--jsonl", "--save", self.snapshot)
                self.assertEqual(rc, 3, stderr)
                report = self.assert_verdict("INCONCLUSIVE", "incomplete_sample", 3)
                self.assertEqual(report["observations"]["partial_samples"], 1)
                self.assertEqual(report["scope"]["failed_dims"], gap.get("failedDims", []))
                self.assertEqual(lines(stdout)[0]["scope"]["status"], "partial")
                self.assertIn("incomplete_sample", read(self.snapshot)["snapshot"]["meta"]["scope"]["reasons"])
                code, _, error = self.invoke("dump", "--all", "--json", "--report", self.report)
                self.assertEqual(code, 3, error)
                self.assertEqual(read(self.report)["status"], "INCONCLUSIVE")

    def test_changes_skip_missing_dimension_not_delete_then_readd(self):
        self.records = [sample(1, 2), dict(sample(2), failedDims=[93]), sample(3, 2)]
        rc, stdout, stderr = self.watch("--changes", "--samples", 3, "--jsonl")
        self.assertEqual(rc, 3, stderr)
        self.assertEqual([frame["changes"] for frame in lines(stdout)[1:]], [[], []])

    def test_world_listing_with_failed_dimension_is_inconclusive(self):
        self.records = [{"mode": "worlds", "worlds": [{"dim": 93, "incomplete": True}]}]
        rc, stdout, stderr = self.invoke("worlds", "--json", "--timeout", "1")
        self.assertEqual(rc, 3, stderr)
        self.assertTrue(json.loads(stdout)["worlds"][0]["incomplete"])
        self.assertEqual(json.loads(stderr)["reason"], "incomplete_sample")

    def test_incomplete_scope_cannot_disprove_a_match(self):
        for frames, extra, reason in (
            ([sample(1, 2, 3), sample(2, 2)], ["--max", "2"], "sample_limit"),
            ([sample(1)], [], "no_target"),
            ([sample(1, 2)], ["--where", "raw.mProgress>8"], "no_target"),
            ([sample(1, 2)], ["--where", "absent=1"], "missing_fields"),
            ([sample(1, None)], [], "missing_fields"),
            ([sample(1, 2, None)], [], "missing_fields"),
        ):
            with self.subTest(reason=reason, extra=extra, samples=len(frames)):
                self.records = frames
                rc, _, err = self.watch(
                    "--until", "raw.mProgress>5", "--require-match", "--samples", len(frames),
                    "--json", *extra,
                )
                self.assertEqual(rc, 3, err)
                self.assertEqual(json.loads(err)["reason"], reason)
                result = self.assert_verdict("INCONCLUSIVE", reason, 3)
                self.assertEqual(result["observations"]["termination"], "samples_exhausted")
        self.records = [sample(5, 9)]
        rc, _, err = self.watch("--until", "raw.mProgress>5", "--require-match",
                                "--samples", 1, "--max", 1, "--json")
        self.assertEqual(rc, 0, err)
        result = self.assert_verdict("PASS", "matched", 0)
        self.assertIn("sample_limit", result["scope"]["reasons"])

    def test_timeout_requires_both_observations_and_any_requested_count(self):
        opts = ["--until", "raw.mProgress>6", "--require-match", "--jsonl"]
        self.records = [{"status": "no-server"}]
        rc, stdout, err = self.watch(*opts)
        self.assertEqual((rc, stdout), (3, ""), err)
        result = self.assert_verdict("INCONCLUSIVE", "timeout", 3)
        self.assertEqual(result["observations"]["agent_status"], "no-server")
        self.records = [sample(10, 2)]
        rc, _, err = self.watch(*opts, "--samples", 2)
        self.assertEqual(rc, 3, err)
        self.assertIn("1 of 2", json.loads(err)["error"])
        self.assert_verdict("INCONCLUSIVE", "timeout", 3)
        rc, _, err = self.watch(*opts)
        self.assertEqual(rc, 1, err)
        self.assert_verdict("FAIL", "timeout", 1)

    def test_conflicting_positions_cannot_trigger_even_if_a_filter_hides_the_conflict(self):
        conflict = sample(2, 0, 6)
        conflict["machines"][1]["x"] = 0
        opts = ["--until", "raw.mProgress>5", "--require-match", "--samples", 1,
                "--json", "--save", self.snapshot]
        for where, count in (([], 2), (["--where", "raw.mProgress>1"], 1)):
            with self.subTest(where=where):
                self.records = [conflict]
                rc, stdout, err = self.watch(*opts, *where)
                self.assertEqual(rc, 3, err)
                frame = json.loads(stdout)
                self.assertEqual(len(frame["machines"]), count)
                self.assertFalse(frame["matched"])
                self.assertEqual(frame["matches"], [])
                self.assertEqual(frame["scope"]["duplicates"], 1)
                self.assertEqual(json.loads(err)["reason"], "duplicate_positions")
                result = self.assert_verdict("INCONCLUSIVE", "duplicate_positions", 3)
                self.assertEqual(result["observations"]["match_count"], 0)
                scope = read(self.snapshot)["snapshot"]["meta"]["scope"]
                self.assertEqual((scope["role"], scope["duplicates"]), ("watch", 1))
                self.assertIn("duplicate_positions", scope["reasons"])

    def test_invalid_coordinates_cannot_supply_a_witness(self):
        for key, value in (("x", None), ("dim", -2147483648), ("dim", True), ("dim", False),
                           ("z", "8"), ("y", True), ("x", 3.25)):
            with self.subTest(key=key, value=value):
                frame = sample(3, 7)
                frame["machines"][0][key] = value
                self.records = [frame]
                rc, stdout, err = self.watch("--until", "raw.mProgress>5", "--require-match",
                                             "--samples", 1, "--jsonl")
                self.assertEqual(rc, 3, err)
                self.assertEqual(json.loads(stdout)["matches"], [])
                report = self.assert_verdict("INCONCLUSIVE", "invalid_positions", 3)
                self.assertEqual(report["scope"]["invalid"], 1)

    def test_a_valid_witness_can_trigger_alongside_bad_positions_and_a_cap(self):
        frame = sample(4, 2, 8, 9, 10)
        frame["machines"][1]["x"] = 0
        frame["machines"][2]["z"] = None
        self.records = [frame]
        rc, stdout, err = self.watch("--where", "raw.mProgress>3", "--until", "raw.mProgress>5",
                                     "--require-match", "--samples", 1, "--max", 4, "--json",
                                     "--save", self.snapshot, "--history", self.history)
        self.assertEqual(rc, 0, err)
        hit, = json.loads(stdout)["matches"]
        self.assertEqual(hit["values"], {"raw.mProgress": 10})
        self.assertEqual(hit["pos"], [3, 65, 8])
        doc = self.assert_verdict("PASS", "matched", 0)
        self.assertEqual(doc["evidence"]["machines"], [hit])
        self.assertEqual(doc["observations"]["match_count"], 1)
        snapshot = read(self.snapshot)
        self.assertEqual([entry["pos"] for entry in snapshot["entries"]], [[3, 65, 8]])
        scope = snapshot["snapshot"]["meta"]["scope"]
        self.assertEqual(scope["role"], "trigger")
        self.assertEqual(set(scope["reasons"]), {"duplicate_positions", "invalid_positions", "sample_limit"})
        history = read(self.history)
        self.assertEqual(history["selection"]["match_count"], 1)
        self.assertEqual(len(history["machines"]), 4)

    def test_bad_hit_does_not_end_watch_before_a_later_valid_hit(self):
        bad = sample(5, 9, 7)
        bad["machines"][1]["x"] = 0
        self.records = [bad, sample(6, 8)]
        rc, stdout, err = self.watch("--until", "raw.mProgress>5", "--require-match",
                                     "--samples", 2, "--jsonl", "--save", self.snapshot)
        self.assertEqual(rc, 0, err)
        frames = lines(stdout)
        self.assertEqual([frame["matched"] for frame in frames], [False, True])
        doc = self.assert_verdict("PASS", "matched", 0)
        self.assertEqual(doc["observations"]["partial_samples"], 1)
        self.assertEqual(doc["evidence"]["tick"], 6)
        self.assertEqual(read(self.snapshot)["snapshot"]["meta"]["scope"]["tick"], 6)

    def test_unavailable_condition_fields_survive_a_trigger_snapshot(self):
        for where in ([], ["--where", "raw.mUpdate=1"], ["--where", "raw.mProgress>1"]):
            with self.subTest(where=where):
                self.records = [sample(8, 6, None)]
                rc, stdout, err = self.watch("--until", "raw.mProgress>5", "--require-match",
                                             "--samples", 1, "--json", "--save", self.snapshot, *where)
                self.assertEqual(rc, 0, err)
                doc = self.assert_verdict("PASS", "matched", 0)
                scope = read(self.snapshot)["snapshot"]["meta"]["scope"]
                self.assertEqual((scope["role"], scope["count"]), ("trigger", 1))
                self.assertEqual(scope["status"], "partial")
                self.assertEqual(scope["missing_fields"], ["raw.mProgress"])
                for key in ("selection", "until_selection", "missing_fields"):
                    self.assertEqual(scope[key], doc["scope"][key])
                    self.assertEqual(scope[key], json.loads(stdout)["scope"][key])

    def test_dump_preserves_pre_filter_duplicate_diagnostics_without_losing_rows(self):
        frame = sample(7, 0, 9)
        frame["machines"][1]["x"] = 0
        self.records = [frame]
        rc, stdout, err = self.invoke("dump", "--out", self.raw, "--all", "--where", "raw.mProgress>5",
                                      "--timeout", "0.02", "--save", self.snapshot, "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual(len(json.loads(stdout)), 1)
        scope = read(self.snapshot)["snapshot"]["meta"]["scope"]
        self.assertEqual((scope["count"], scope["duplicates"]), (1, 1))
        self.assertIn("duplicate_positions", scope["reasons"])

    def test_stop_interruption_and_process_exit_are_distinct(self):
        opts = ["--until", "raw.mProgress>6", "--require-match", "--samples", 2, "--json"]
        self.records = [sample(10, 2), {"status": "stopped"}]
        rc, stdout, err = self.watch(*opts)
        self.assertEqual(rc, 3, err)
        self.assertEqual(json.loads(stdout)["tick"], 10)
        self.assert_verdict("INCONCLUSIVE", "stopped_or_superseded", 3)
        self.stop.assert_not_called()
        self.records = [sample(11, 3)]
        self.alive.return_value = False
        rc, _, err = self.watch(*opts)
        self.assertEqual(rc, 3, err)
        self.assert_verdict("INCONCLUSIVE", "process_exit", 3)
        self.stop.assert_not_called()
        self.alive.return_value = True
        with mock.patch.object(live, "follow_samples", side_effect=KeyboardInterrupt):
            rc, _, err = self.watch(*opts)
        self.assertEqual(rc, 3, err)
        self.assert_verdict("INCONCLUSIVE", "interrupted", 3)
        self.stop.assert_called_once()

    def test_unobserved_or_short_watches_are_not_successful_after_stop(self):
        for records, options, expected in (
            ([], [], 1),
            ([sample(1, 2)], ["--samples", 2], 1),
            ([sample(1, 2)], [], 0),
        ):
            self.records = records + [{"status": "stopped"}]
            rc, _, err = self.watch("--json", *options)
            self.assertEqual(rc, expected, err)
            self.assert_verdict("FAIL" if rc else "PASS", "stopped_or_superseded", rc)

    def test_disconnect_followed_by_reload_does_not_prove_a_miss(self):
        self.records = [sample(1, 1), {"status": "no-server"}, sample(2, 2)]
        opts = ("--samples", 2, "--require-match", "--until", "raw.mProgress>5", "--changes", "--json")
        rc, stdout, err = self.watch(*opts)
        self.assertEqual(rc, 3, err)
        self.assertEqual(json.loads(stdout)[1]["changes"], [])
        report = self.assert_verdict("INCONCLUSIVE", "incomplete_sample", rc)
        self.assertIn("incomplete_sample", report["observations"]["partial_reasons"])
        # A reliable positive witness still proves the existential assertion.
        self.records[-1] = sample(2, 6)
        rc, _, err = self.watch(*opts)
        self.assertEqual(rc, 0, err)

    def test_damaged_or_unfinished_current_frame_is_a_gap_at_deadline(self):
        def damaged(pid, options, java=None):
            self.emit(pid, options)
            name = dict(pair.split("=", 1) for pair in options.split(";"))["session"]
            with self.raw.open("ab") as stream:
                stream.write(('{"_session":"' + name + '","tick":2,"machines":[').encode())
                if not trailing:
                    stream.write(b"\n")
                    stream.write((json.dumps({"_session": name, **sample(3, 1)}) + "\n").encode())

        self.records = [sample(1, 1)]
        with mock.patch.object(live, "attach_agent", damaged):
            for trailing in (False, True):
                rc, _, err = self.watch("--require-match", "--until", "raw.mProgress>5", "--json")
                self.assertEqual(rc, 3, err)
                self.assert_verdict("INCONCLUSIVE", "incomplete_sample", rc)

    def test_partial_record_is_retried_and_foreign_damage_is_ignored(self):
        self.raw.write_bytes(b'{"_session":"mine","tick":4,"machines":[')
        self.assertEqual(sampler.read_complete(self.raw, session="mine"), ([], 0))
        with self.raw.open("ab") as stream:
            stream.write(b']}\n{"_session":"other","tick":')
        self.assertEqual(list(sampler.follow_samples(self.raw, session="mine", timeout_s=0.01)),
                         [{"tick": 4, "machines": []}])

    def test_capped_view_uses_only_shared_positions_on_both_sides(self):
        a, b, c, d = sample(1, 1), sample(2, 2, 3), sample(3, 3), sample(4, 3)
        c["machines"][0]["x"] = 1
        self.records = [a, b, c, d]
        rc, stdout, err = self.watch("--samples", 4, "--changes", "--max", 2, "--json")
        self.assertEqual(rc, 0, err)
        frames = json.loads(stdout)
        self.assertEqual([c["status"] for c in frames[1]["changes"]], ["changed"])
        self.assertEqual(frames[2]["changes"], [])
        self.assertCountEqual([c["status"] for c in frames[3]["changes"]], ["added", "removed"])

    def test_filter_hidden_duplicate_is_not_a_reliable_field_delta(self):
        conflict = sample(2, 0, 7)
        conflict["machines"][1]["x"] = 0
        self.records = [sample(1, 1), conflict, sample(3, 2)]
        rc, out, err = self.watch("--samples", 3, "--changes", "--where", "raw.mProgress>0", "--json")
        self.assertEqual(rc, 0, err)
        self.assertEqual([f["changes"] for f in json.loads(out)[1:]], [[], []])

    def test_attach_failure_and_agent_error_are_machine_readable(self):
        with mock.patch.object(live, "attach_agent", side_effect=live.AttachError("连接失败")):
            rc, stdout, err = self.watch("--jsonl")
        self.assertEqual((rc, stdout), (2, ""))
        self.assertEqual(json.loads(err)["error"], "连接失败")
        self.assert_verdict("ERROR", "attach_failed", 2)
        self.stop.assert_not_called()
        self.records = [{"status": "error", "message": "agent failed"}]
        rc, stdout, err = self.watch("--json")
        self.assertEqual((rc, stdout), (2, ""))
        self.assertEqual(json.loads(err)["error"], "agent failed")
        self.assert_verdict("ERROR", "agent_error", 2)
        self.stop.assert_called_once()

    def test_all_destinations_are_distinct_before_attach(self):
        log = self.raw.with_suffix(".jsonl.log")
        for path in (self.raw, self.history, self.report, log):
            path.write_bytes(b"preserve")
        with mock.patch.object(live, "attach_agent") as attach:
            for args in (
                ("--history", self.raw), ("--history", log),
                ("--history", self.report), ("--save", self.report),
                ("--history", self.history, "--save", self.history),
                ("--report", self.raw), ("--report", log),
            ):
                with self.subTest(args=args):
                    rc, _, err = self.watch("--jsonl", *args)
                    self.assertEqual(rc, 2, err)
                    self.assertEqual(json.loads(err)["code"], 2)
                    for path in (self.raw, self.history, self.report, log):
                        self.assertEqual(path.read_bytes(), b"preserve")
            attach.assert_not_called()

    def test_require_match_and_until_are_validated_before_attach(self):
        with mock.patch.object(live, "attach_agent") as attach:
            for options in (["--require-match"], ["--until", "invalid"]):
                rc, _, err = self.watch("--jsonl", *options)
                self.assertEqual(rc, 2)
                self.assertIn("--until", json.loads(err)["error"])
            attach.assert_not_called()

    def test_dump_keeps_full_snapshot_with_scope_and_reports_filtered_data(self):
        self.records = [sample(123, 1, 6)]
        opts = ["--all", "--out", self.raw, "--max", 2, "--report", self.report, "--json"]
        rc, stdout, err = self.invoke("dump", *opts, "--where", "raw.mProgress>4",
                                      "--save", self.snapshot, "--fields", "other")
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(stdout)[0]["fields"], {})
        result = read(self.report)
        snapshot = read(self.snapshot)
        self.assertEqual(snapshot["entries"][0]["fields"]["raw"]["mProgress"], 6)
        scope = snapshot["snapshot"]["meta"]["scope"]
        self.assertEqual(scope, result["scope"])
        self.assertEqual((scope["role"], scope["raw_count"], scope["count"]), ("dump", 2, 1))
        self.assertEqual((scope["time"], scope["tick"]), (1123, 123))
        self.assertIn("sample_limit", scope["reasons"])
        rc, stdout, err = self.invoke("dump", *opts, "--where", "raw.mProgress>9")
        self.assertEqual((rc, stdout), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "filtered_out")
        self.assertEqual(read(self.report)["scope"]["count"], 0)
        self.records = [sample(124), {"status": "done"}]
        rc, stdout, err = self.invoke("dump", *opts)
        self.assertEqual((rc, stdout), (1, ""))
        self.assertEqual(json.loads(err)["reason"], "no_target")
        self.assertEqual(read(self.report)["scope"]["tick"], 124)

    def test_inspection_error_and_stop_json(self):
        self.records = [{"status": "no-server"}]
        for command in (["chunk", "--dim", 0, "--x", -1, "--z", 1],
                        ["te", "--dim", 0, "--pos", "-1,2,3"], ["worlds"]):
            rc, stdout, err = self.invoke(*command, "--timeout", "0.02", "--json")
            self.assertEqual((rc, stdout), (1, ""))
            self.assertEqual(json.loads(err)["reason"], "no_server")
        rc, _, err = self.invoke("te", "--dim", 0, "--pos", "broken", "--json")
        self.assertEqual(rc, 2)
        self.assertEqual(json.loads(err)["reason"], "invalid_position")
        rc, stdout, err = self.invoke("stop", "--json")
        self.assertEqual(rc, 0, err)
        self.assertTrue(json.loads(stdout)["requested"])

    def test_stream_stops_parsing_backlog_after_requested_sample(self):
        self.raw.write_text((json.dumps(sample(1, 7)) + "\n") * 100, encoding="utf-8")
        with mock.patch.object(sampler.json, "loads", wraps=json.loads) as loads:
            result = list(sampler.follow_samples(self.raw, max_machine_samples=1))
        self.assertEqual(result, [sample(1, 7)])
        self.assertEqual(loads.call_count, 1)
