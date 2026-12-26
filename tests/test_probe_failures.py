"""Probe failures with isolated output, configuration and stop requests."""

import base64
import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest import mock

from gtnh_save_inspector import live
from gtnh_save_inspector.cli import main as cli
from gtnh_save_inspector.live import attach, sampler
from tests.test_gui_live import fake_attach


class ProbeFailureTest(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.out = self.root / "stream.jsonl"
        stack.enter_context(mock.patch.dict(os.environ, {
            "GTNH_INSPECTOR_CONFIG": str(self.root / "config.json"),
        }))
        stack.enter_context(mock.patch.object(attach, "stop_flag_path",
                                              return_value=self.root / "probe.stop"))
        self.agent = stack.enter_context(mock.patch.object(live, "attach_agent", return_value=""))

    def run_probe(self, command, *options):
        args = ["probe", command, "--all"]
        supplied = {str(token).partition("=")[0] for token in options}
        for flag, default in (("--pid", os.getpid()), ("--out", self.out), ("--timeout", "0.05")):
            if flag not in supplied:
                args.extend((flag, str(default)))
        args.extend(options)
        with contextlib.redirect_stdout(io.StringIO()) as stdout, \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = cli.main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_locked_options_file_never_hides_attach_result(self):
        options = "out=探针.jsonl;filter=" + "a" * 900
        unlink = Path.unlink
        for failed in (False, True):
            paths = []
            retries = []
            cleaned = threading.Event()

            def loader(pid, jar, attach_dir, encoded, candidates):
                self.assertTrue(encoded.startswith("file64="))
                path = Path(base64.b64decode(encoded.split("=", 1)[1]).decode("utf-8"))
                self.assertEqual(path.read_text(encoding="utf-8"), options)
                paths.append(path)
                if failed:
                    raise attach.AttachError("agent rejected")
                return "attached"

            def locked_once(path, *args, **kwargs):
                if path not in paths:
                    return unlink(path, *args, **kwargs)
                retries.append(path)
                if len(retries) == 1:
                    raise PermissionError("options still open")
                unlink(path, *args, **kwargs)
                cleaned.set()

            with self.subTest(failed=failed), \
                    mock.patch.object(tempfile, "tempdir", str(self.root)), \
                    mock.patch.object(attach, "java_candidates", return_value=["java"]), \
                    mock.patch.object(attach, "ensure_artifacts", return_value=("test.jar", ".")), \
                    mock.patch.object(attach, "_load_agent", side_effect=loader), \
                    mock.patch.object(Path, "unlink", locked_once):
                if failed:
                    with self.assertRaisesRegex(attach.AttachError, "agent rejected"):
                        attach.attach_agent(os.getpid(), options)
                else:
                    self.assertEqual(attach.attach_agent(os.getpid(), options), "attached")
                self.assertTrue(cleaned.wait(2))
                self.assertFalse(paths[0].exists())

    def test_output_conflicts_rejected_before_attach(self):
        for command in ("dump", "watch"):
            for save in (self.out, self.out.with_suffix(".jsonl.log")):
                with self.subTest(command=command, save=save):
                    save.write_text("preserve", encoding="utf-8")
                    code, _, err = self.run_probe(command, "--save", str(save))
                    self.assertEqual(code, 2, err)
                    self.assertIn("--save", err)
                    self.assertEqual(save.read_text(encoding="utf-8"), "preserve")
                    self.agent.assert_not_called()

    def test_hard_link_to_output_rejected_before_attach(self):
        self.out.write_text("preserve", encoding="utf-8")
        save = self.root / "snapshot.json"
        try:
            os.link(self.out, save)
        except OSError as exc:
            self.skipTest(str(exc))
        code, _, err = self.run_probe("watch", "--save", str(save))
        self.assertEqual(code, 2, err)
        self.agent.assert_not_called()

    def test_exit_drains_current_session_without_writing_a_stop_flag(self):
        def emit(pid, args, java=None):
            name = dict(part.split("=", 1) for part in args.split(";"))["session"]
            self.out.write_text(
                '{"_session":"different","tick":1,"machines":[]}' + "\n" +
                json.dumps({"_session": name, "tick": 2, "machines": []}) + "\n" +
                '{"tick":3,"machines":[]}\n' +
                json.dumps({"_session": name, "tick": 4, "machines": []}) + "\n" +
                '{"tick":5,', encoding="utf-8",
            )

        self.agent.side_effect = emit
        with mock.patch.object(cli, "process_alive", return_value=False), \
                mock.patch.object(sampler.time, "sleep", side_effect=AssertionError("still waiting")):
            code, stdout, err = self.run_probe("watch", "--timeout", "0", "--jsonl")
        self.assertEqual(code, 1, err)
        self.assertIn("process exited", err)
        self.assertEqual([json.loads(s)["tick"] for s in stdout.splitlines()], [2, 4])  # skip untagged rows
        self.assertFalse(list(self.root.glob("probe.stop.*")))

    def test_requested_samples_already_complete_when_target_exits(self):
        self.agent.side_effect = lambda *a, **kw: fake_attach(*a, **kw, acknowledge=False)
        with mock.patch.object(cli, "process_alive", return_value=False):
            code, stdout, err = self.run_probe("watch", "--samples", "1", "--jsonl")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(stdout)["tick"], 42)
        self.assertFalse(list(self.root.glob("probe.stop.*")))

    def test_timeout_requires_requested_machine_samples(self):
        def emit(pid, args, java=None):
            session = Path(dict(part.split("=", 1) for part in args.split(";"))["stop"]).name
            rows = [{"status":"no-server"}, {"tick":1,"machines":[]}]
            self.out.write_text("".join(json.dumps(dict(row, _session=session)) + "\n" for row in rows),
                                encoding="utf-8")

        self.agent.side_effect = emit
        with mock.patch.object(cli, "stop_session", return_value=True) as stop:
            code, stdout, err = self.run_probe("watch", "--samples", "3", "--jsonl")
        self.assertEqual(code, 1, err)
        self.assertEqual(json.loads(stdout)["tick"], 1)
        self.assertIn("1 of 3", err)
        stop.assert_called_once()

    def test_watch_timeout_without_sample_target_requires_a_sample(self):
        def title_screen(pid, args, java=None):
            session = Path(dict(part.split("=", 1) for part in args.split(";"))["stop"]).name
            rows = [{"status":"no-server"}]
            self.out.write_text("".join(json.dumps(dict(row, _session=session)) + "\n" for row in rows), encoding="utf-8")

        self.agent.side_effect = title_screen
        with mock.patch.object(cli, "stop_session", return_value=True) as stop:
            code, stdout, err = self.run_probe("watch", "--jsonl")
        self.assertEqual((code, stdout), (1, ""))
        self.assertIn("without receiving a sample", err)
        stop.assert_called_once()

        self.agent.side_effect = fake_attach
        code, stdout, err = self.run_probe("watch", "--jsonl")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(stdout)["tick"], 42)

    def test_invalid_probe_numbers_rejected_before_attach(self):
        for option, value in (
            ("--timeout", "nan"), ("--timeout", "inf"), ("--timeout", "-1"),
            ("--samples", "-1"), ("--samples", "2147483648"), ("--pid", "0"),
            ("--dim", "2147483648"), ("--max", "-1"), ("--min-delta", "-1"),
            ("--interval", "9223372036854775808"),
        ):
            with self.subTest(option=option, value=value):
                with mock.patch.object(live, "follow_samples", return_value=()):
                    code, stdout, err = self.run_probe("watch", option, value)
                self.assertEqual((code, stdout), (2, ""), err)
                self.assertIn(option, err)
                self.agent.assert_not_called()

    def test_empty_stop_is_not_success_but_until_overrides_sample_count(self):
        def stopped(pid, args, java=None):
            session = Path(dict(part.split("=", 1) for part in args.split(";"))["stop"]).name
            rows = [{"status":"stopped"}]
            self.out.write_text("".join(json.dumps(dict(row, _session=session)) + "\n" for row in rows), encoding="utf-8")

        self.agent.side_effect = stopped
        code, _, err = self.run_probe("watch", "--samples", "3")
        self.assertEqual(code, 1, err)
        self.assertIn("stopped_or_superseded", err)
        self.assertFalse(list(self.root.glob("probe.stop.*")))
        self.agent.side_effect = fake_attach
        code, _, err = self.run_probe("watch", "--samples", "3", "--until", "raw.mProgress>0")
        self.assertEqual(code, 0, err)
        self.assertIn("--until condition met", err)
        self.assertFalse(list(self.root.glob("probe.stop.*")))

    def test_target_exit_during_stop_removes_orphan(self):
        def lose_target(stop, out, **kwargs):
            stop.write_text("stop\n", encoding="ascii")
            return False

        with mock.patch.object(cli, "process_alive", side_effect=[True, False]), \
                mock.patch.object(cli, "stop_session", side_effect=lose_target) as request:
            code, _, err = self.run_probe("dump", "--timeout", "0")
        self.assertEqual(code, 1, err)
        request.assert_called_once()
        self.assertFalse(list(self.root.glob("probe.stop.*")))

    def test_closed_diagnostic_pipe_still_stops_the_watch(self):
        with mock.patch.object(cli, "stop_session", return_value=True) as stop, \
                mock.patch("builtins.print", side_effect=[BrokenPipeError("pipe closed"), None]):
            code, _, _ = self.run_probe("watch")
        self.assertEqual(code, 2)
        self.agent.assert_called_once()
        stop.assert_called_once()
