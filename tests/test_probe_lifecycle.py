"""Probe session boundaries. No real game or shared stop flag is used."""

import base64
import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from gtnh_save_inspector import live
from gtnh_save_inspector.cli.main import main
from gtnh_save_inspector.gui import server
from gtnh_save_inspector.live import attach
from tests.test_gui_live import fake_attach


def append_record(path, record):
    with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record, ensure_ascii=False) + "\n")


class ProbeLifecycleTest(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        stack.enter_context(mock.patch.dict(os.environ, {
            "GTNH_INSPECTOR_CONFIG": str(self.root / "config.json"),
        }))
        stack.enter_context(mock.patch.object(attach, "stop_flag_path",
                                              return_value=self.root / "probe.stop"))
        # Test outputs never have a JVM holding them open. The temporary
        # directory handles cleanup without leaving retry timers behind.
        stack.enter_context(mock.patch.object(server, "_cleanup_later"))
        self.app = server.GuiServer(workspace=str(self.root))
        stack.callback(self.app.stop)
        self.body = {"pid": os.getpid(), "all": True}
        self.inspect = dict(self.body, dim=180, pos=[1, 2, 3])

    def run_cli(self, command, out, attach_agent, *options):
        args = ["probe", command, "--pid", str(os.getpid()), "--out", str(out),
                "--timeout", "0.1", "--json", *options]
        with mock.patch.object(live, "attach_agent", side_effect=attach_agent), \
                contextlib.redirect_stdout(io.StringIO()) as stdout, \
                contextlib.redirect_stderr(io.StringIO()) as stderr:
            code = main(args)
        return code, stdout.getvalue(), stderr.getvalue()

    def test_invalid_operators_fail_before_attaching_or_replacing_a_watch(self):
        out = self.root / "unused.jsonl"
        with mock.patch.object(server, "attach_agent", side_effect=fake_attach):
            self.app.connect_live(self.body)
        original = self.app._live
        for value in ("progress>", "progress>=  ", "progress><5", "progress=>20"):
            for mode, option in (("watch", "where"), ("watch", "until"), ("dump", "where")):
                with self.subTest(value=value, mode=mode, option=option):
                    attach_request = mock.Mock(side_effect=AssertionError("must not attach"))
                    code, output, _ = self.run_cli(mode, out, attach_request, "--" + option, value)
                    self.assertEqual((code, output), (2, ""))
                    attach_request.assert_not_called()
                    with self.assertRaises(server.ApiError) as failure:
                        self.app.connect_live({**self.body, option: value})
                    self.assertEqual(failure.exception.status, 400)
                    self.assertIs(self.app._live, original)
        self.assertFalse(out.exists())

    def test_invalid_probe_numbers_leave_existing_watch_running(self):
        with mock.patch.object(server, "attach_agent", side_effect=fake_attach) as attached:
            self.app.connect_live(dict(self.body, dims=["DIM-1", 180], min_delta=str(1 << 64)))
            original = self.app._live
            self.assertEqual(original.min_delta, 1 << 64)
            for key, value in (
                ("pid", 0), ("max", -1), ("interval", float("inf")), ("dims", ["invalid"]),
                ("dims", [1 << 31]), ("min_delta", 1.5),
            ):
                with self.subTest(key=key, value=value), self.assertRaises(server.ApiError):
                    self.app.connect_live({**self.body, key: value})
            for pos in ([1.5, 2, 3], [1, 2, 1 << 31], [1, True, 3]):
                with self.subTest(pos=pos), self.assertRaises(server.ApiError):
                    self.app.live_inspect("te", dict(self.inspect, pos=pos))
            self.assertIs(self.app._live, original)
            self.assertTrue(original.thread.is_alive())
            attached.assert_called_once()

    def test_reused_log_only_reads_current_session(self):
        out = self.root / "probe.jsonl"
        append_record(out, {"mode": "worlds", "worlds": [{"dim": 1}], "name": "旧世界"})
        append_record(out, {"tick": 1, "machines": []})
        append_record(out, {"status": "done"})
        original = out.read_bytes()

        def append_sample(pid, args, java=None):
            name = Path(dict(part.split("=", 1) for part in args.split(";"))["stop"]).name
            if "mode=worlds" in args:
                append_record(out, {"_session": name, "mode": "worlds", "worlds": [{"dim": 180}]})
            else:
                fake_attach(pid, args, acknowledge=False)
            append_record(out, {"_session": name, "status": "done"})

        code, output, err = self.run_cli("worlds", out, append_sample)
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(output)["worlds"], [{"dim": 180}])
        code, output, err = self.run_cli("watch", out, append_sample, "--all", "--samples", "1")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(output)["tick"], 42)
        self.assertTrue(out.read_bytes().startswith(original))
        self.assertFalse(list(self.root.glob("probe.stop.*")))

    def test_old_done_cannot_cancel_stop_of_slow_dump(self):
        out = self.root / "probe.jsonl"
        append_record(out, {"tick": 1, "machines": [{"class": "MTEUnknown", "fields": {}}]})
        append_record(out, {"status": "stopped"})
        requests = []

        def delayed_attach(pid, args, java=None):
            requests.append(Path(dict(part.split("=", 1) for part in args.split(";"))["stop"]))

        code, output, _ = self.run_cli("dump", out, delayed_attach, "--all")
        self.assertEqual(code, 1)
        self.assertEqual(output, "")
        self.assertEqual(len(requests), 1)
        self.assertTrue(requests[0].exists())
        append_record(out, {"status": "stopped"})
        self.assertFalse(attach.stop_acknowledged(requests[0], out))
        append_record(out, {"_session": requests[0].name, "status": "stopped"})
        self.assertTrue(attach.stop_acknowledged(requests[0], out))
        self.assertFalse(requests[0].exists())

    def test_shared_output_ignores_other_sampler_and_leaves_no_flag(self):
        out = self.root / "probe.jsonl"

        def interleaved(pid, args, java=None):
            name = dict(part.split("=", 1) for part in args.split(";"))["session"]
            append_record(out, {"_session": "old", "status": "stopped"})
            append_record(out, {"_session": "next", "tick": 2, "machines": []})
            append_record(out, {"_session": name, "tick": 3, "machines": []})
            append_record(out, {"_session": name, "status": "stopped"})
            append_record(out, {"_session": "next", "tick": 4, "machines": []})

        code, output, err = self.run_cli("watch", out, interleaved, "--all")
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(output), {"tick": 3, "machines": []})
        self.assertFalse(list(self.root.glob("probe.stop.*")))

    def test_stop_finds_its_own_terminal_behind_a_large_new_sample(self):
        out = self.root / "shared.jsonl"
        flag = attach.session_stop_path(os.getpid())
        append_record(out, {"_session": flag.name, "status": "done"})
        start = out.stat().st_size
        append_record(out, {"_session": "other", "status": "done"})
        self.assertFalse(attach.stop_session(flag, out, timeout=0, offset=start))
        self.assertTrue(flag.exists())
        append_record(out, {"_session": flag.name, "status": "stopped"})
        append_record(out, {"_session": "next", "machines": ["x" * 8192]})
        self.assertTrue(attach.stop_session(flag, out, timeout=0, offset=start))
        self.assertFalse(flag.exists())

    def test_failed_flag_replace_removes_staging_file(self):
        flag = attach.session_stop_path(os.getpid())
        with mock.patch.object(Path, "replace", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                attach.stop_session(flag, self.root / "probe.jsonl")
        self.assertFalse(list(self.root.glob("probe.stop.*")))

    def test_long_options_survive_attach_failure_and_are_then_removed(self):
        original = "out=test.jsonl;filter=" + ",".join("#%d" % i for i in range(400))
        requests = []

        def fail_attach(pid, jar, attach_dir, options, candidates):
            self.assertTrue(options.startswith("file64="))
            path = Path(base64.b64decode(options.split("=", 1)[1]).decode("utf-8"))
            self.assertEqual(path.read_text(encoding="utf-8"), original)
            requests.append(path)
            raise attach.AttachError("test failure")

        with mock.patch.object(attach, "java_candidates", return_value=["java"]), \
                mock.patch.object(attach, "ensure_artifacts", return_value=("test.jar", ".")), \
                mock.patch.object(attach, "_load_agent", side_effect=fail_attach):
            with self.assertRaisesRegex(attach.AttachError, "test failure"):
                attach.attach_agent(os.getpid(), original)
        self.assertEqual(len(requests), 1)
        self.assertFalse(requests[0].exists())

    @unittest.skipUnless(shutil.which("javac") and shutil.which("java"), "requires a JDK")
    def test_bundled_agent_reads_complete_options_and_checks_host_ancestry(self):
        # Keep the target ID and limits beyond the native attach buffer.
        output = self.root / "采样;结果.jsonl"
        stop = self.root / "停止;probe.stop.test"
        options = (attach.probe_paths(output, stop) + ";filter="
                   + ",".join("#%d" % i for i in range(21000, 21210))
                   + ",#201;interval=100;samples=1;max=3")
        files = {
            "BaseMetaTileEntity.java": """
package gregtech.api.metatileentity;
public class BaseMetaTileEntity { public int mID = 201; }
""",
            "BaseMetaPipeEntity.java": """
package gregtech.api.metatileentity;
public class BaseMetaPipeEntity {}
""",
            "ProbeFilterHarness.java": """
import java.nio.file.*;
public class ProbeFilterHarness {
    static class BaseMetaTileEntity {}
    static class BaseMetaPipeEntity {}
    static class Addon extends gregtech.api.metatileentity.BaseMetaTileEntity {}
    static class Child extends Addon {}
    public static void main(String[] args) throws Exception {
        Child good = new Child();
        if (!LiveProbeAgent16.isGregTechTile(good)
            || !LiveProbeAgent16.isGregTechTile(new gregtech.api.metatileentity.BaseMetaPipeEntity())
            || LiveProbeAgent16.isGregTechTile(new BaseMetaTileEntity())
            || LiveProbeAgent16.isGregTechTile(new BaseMetaPipeEntity())
            || LiveProbeAgent16.isGregTechTile(null)) throw new AssertionError("host");
        LiveProbeAgent16.agentmain(args[0], null);
        LiveProbeAgent16.Session session = LiveProbeAgent16.current;
        if (session.maxMachines != 3 || session.samplesLeft != 1 || session.intervalMs != 100
            || !session.filter.matches(good, new Object())) throw new AssertionError("options");
        good.mID = 202;
        if (session.filter.matches(good, new Object())) throw new AssertionError("wrong ID");
        Path flag = Files.createFile(Paths.get(session.stopPath));
        long until = System.nanoTime() + 5000000000L;
        while (Files.exists(flag)) {
            if (System.nanoTime() > until) throw new AssertionError("stop");
            Thread.sleep(20);
        }
    }
}
""",
        }
        for name, source in files.items():
            (self.root / name).write_text(source, encoding="utf-8")
        jar = Path(attach.__file__).parent / "agent" / attach.AGENT_JAR_NAME
        subprocess.run(["javac", "--release", "8", "-cp", str(jar), "-d", ".", *files],
                       cwd=self.root, check=True, timeout=30)
        with attach._attach_options(jar, options) as encoded:
            self.assertTrue(encoded.startswith("file64="))
            subprocess.run(["java", "-cp", os.pathsep.join((".", str(jar))),
                            "ProbeFilterHarness", encoded], cwd=self.root, check=True, timeout=20)
        self.assertFalse(stop.exists())
        self.assertEqual(live.read_samples(output, session=stop.name)[-1]["status"], "stopped")

    def test_interrupted_inspect_does_not_reclaim_another_clients_probe(self):
        def interrupt(pid, args, java=None):
            options = dict(part.split("=", 1) for part in args.split(";"))
            if options.get("mode") == "te":
                append_record(options["out"], {"_session": "other", "mode": "te"})
                append_record(options["out"], {
                    "_session": Path(options["stop"]).name, "status": "stopped",
                })
            else:
                fake_attach(pid, args, java)

        with mock.patch.object(server, "attach_agent", side_effect=interrupt) as calls:
            self.app.connect_live(self.body)
            with self.assertRaises(server.ApiError) as failure:
                self.app.live_inspect("te", self.inspect)
            self.assertEqual(failure.exception.status, 409)
            self.assertEqual(self.app.live_state()["status"], "disconnected")
            self.assertEqual(calls.call_count, 2)

    def test_inspect_does_not_report_failed_resume_as_running(self):
        attempts = []

        def fail_resume(pid, args, java=None):
            attempts.append(args)
            if len(attempts) == 3:
                raise server.AttachError("could not resume")
            fake_attach(pid, args, java)

        with mock.patch.object(server, "attach_agent", side_effect=fail_resume):
            self.app.connect_live(self.body)
            result = self.app.live_inspect("te", self.inspect)
        self.assertEqual(result["mode"], "te")
        self.assertTrue(result["watch_stopped"])
        self.assertFalse(result["watch_resumed"])
        self.assertEqual(self.app.live_state()["status"], "error")
        self.assertIn("could not resume", self.app.live_state()["error"])

    def test_failed_inspection_restores_a_running_watch(self):
        def fail_inspection(pid, args, java=None):
            if "mode=te" in args:
                raise server.AttachError("inspection rejected")
            fake_attach(pid, args, java)

        with mock.patch.object(server, "attach_agent", side_effect=fail_inspection):
            self.app.connect_live(self.body)
            previous = self.app._live
            with self.assertRaises(server.ApiError) as failure:
                self.app.live_inspect("te", self.inspect)
        self.assertEqual(failure.exception.status, 502)
        self.assertFalse(previous.thread.is_alive())
        self.assertIsNot(self.app._live, previous)
        self.assertIn(self.app.live_state()["status"], ("connecting", "running"))
        self.assertEqual(self.app.stop_live()["status"], "stopped")

    def test_inspect_never_restarts_an_inactive_watch(self):
        for reason in ("error", "stopped"):
            with self.subTest(reason=reason):
                def inactive(pid, args, java=None):
                    if "mode=te" in args:
                        return fake_attach(pid, args, java)
                    if reason == "error":
                        raise server.AttachError("initial attach failed")
                    opts = dict(part.split("=", 1) for part in args.split(";"))
                    append_record(opts["out"], {"_session": Path(opts["stop"]).name, "status": "stopped"})

                with mock.patch.object(server, "attach_agent", side_effect=inactive) as calls:
                    self.app.connect_live(self.body)
                    if self.app._live.thread:
                        self.app._live.thread.join(timeout=2)
                    self.assertEqual(self.app.live_state()["status"], reason)
                    result = self.app.live_inspect("te", self.inspect)
                self.assertFalse(result["watch_stopped"])
                self.assertFalse(result["watch_resumed"])
                self.assertEqual(calls.call_count, 2)

    def test_pending_inspection_blocks_new_attachments_until_game_exits(self):
        def no_ack(pid, args, java=None):
            fake_attach(pid, args, java, acknowledge=False)

        with mock.patch.object(server, "attach_agent", side_effect=no_ack) as calls, \
                mock.patch.object(server, "stop_session",
                                  side_effect=lambda flag, out: attach.stop_session(flag, out, 0)):
            self.app.live_inspect("te", self.inspect)
            self.assertEqual(self.app.live_state()["status"], "stopping")
            with self.assertRaises(server.ApiError) as error:
                self.app.connect_live(self.body)
            self.assertEqual(error.exception.status, 409)
            self.assertEqual(calls.call_count, 1)
            with mock.patch.object(server, "process_alive", return_value=False):
                self.assertEqual(self.app.live_state()["status"], "stopped")
            self.assertEqual(self.app.live_state()["status"], "disconnected")
            self.assertFalse(list(self.root.glob("probe.stop.*")))

    def test_inspection_retries_unwritten_stop_without_losing_control(self):
        def title_screen(pid, args, java=None):
            params = dict(part.split("=", 1) for part in args.split(";"))
            append_record(params["out"], {"_session": Path(params["stop"]).name, "status": "no-server"})

        with mock.patch.object(server, "attach_agent", side_effect=title_screen) as calls, \
                mock.patch.object(Path, "replace", side_effect=PermissionError("file busy")):
            with self.assertRaises(server.ApiError) as failure:
                self.app.live_inspect("te", self.inspect)
            self.assertEqual(failure.exception.status, 500)
            state = self.app.live_state()
            self.assertEqual(state["status"], "stopping")
            self.assertIn("file busy", state["error"])
            self.assertEqual(self.app.stop_live()["status"], "stopping")
            self.assertFalse(list(self.root.glob("probe.stop.*")))
            self.app._prune_workspace(keep=0)
            self.assertTrue(list(self.root.glob("inspect-*.jsonl")))
            with self.assertRaises(server.ApiError) as conflict:
                self.app.connect_live(self.body)
            self.assertEqual(conflict.exception.status, 409)
            self.assertEqual(calls.call_count, 1)

        self.assertEqual(self.app.stop_live()["status"], "stopping")
        flag, = self.root.glob("probe.stop.*")
        self.assertEqual(flag.read_text(encoding="ascii"), "stop\n")
        with mock.patch.object(server, "stop_session") as duplicate:
            self.assertEqual(self.app.live_state()["status"], "stopping")
            flag.unlink()
            self.assertEqual(self.app.live_state()["status"], "stopped")
            duplicate.assert_not_called()
        self.assertEqual(self.app.live_state()["status"], "disconnected")

    def test_failed_stop_write_keeps_watch_available_for_retry(self):
        with mock.patch.object(server, "attach_agent", side_effect=fake_attach):
            self.app.connect_live(self.body)
        watch = self.app._live
        with mock.patch.object(server, "stop_session", side_effect=PermissionError("access denied")):
            with self.assertRaises(server.ApiError) as failure:
                self.app.stop_live()
        self.assertEqual(failure.exception.status, 500)
        self.assertIn("access denied", str(failure.exception))
        self.assertIn(self.app.live_state()["status"], ("connecting", "running"))
        self.assertTrue(watch.thread.is_alive())
        self.assertFalse(watch.stop_event.is_set())
        self.assertEqual(self.app.stop_live()["status"], "stopped")
        self.assertFalse(watch.thread.is_alive())

    def test_workspace_cleanup_protects_current_watch(self):
        with mock.patch.object(server, "attach_agent", side_effect=fake_attach):
            self.app.connect_live(self.body)
        out = Path(self.app._live.out)
        log = Path(str(out) + ".log")
        log.write_text("active", encoding="utf-8")
        stale = self.root / "probe-2147483647-1700000000000000000.jsonl"
        history = self.root / "probe-history.jsonl"
        history.write_text("saved CLI history", encoding="utf-8")
        stale.write_text("old", encoding="utf-8")
        status, result = self.app.handle_api("POST", "/api/workspace/clean", {}, {"keep": 0})
        self.assertEqual(status, 200)
        self.assertEqual(result["removed"], 1)
        self.assertFalse(stale.exists())
        self.assertTrue(history.exists())
        self.assertTrue(out.exists())
        self.assertTrue(log.exists())
        self.assertEqual(self.app.stop_live()["status"], "stopped")
        self.assertFalse(out.exists())
        self.assertFalse(log.exists())

    def test_state_remains_queryable_during_stop(self):
        entered = threading.Event()
        release = threading.Event()

        def wait_for_ack(flag, out):
            entered.set()
            return release.wait(timeout=5)

        def start(pid, args, java=None):
            fake_attach(pid, args, java, acknowledge=False)

        with mock.patch.object(server, "attach_agent", side_effect=start), \
                mock.patch.object(server, "stop_session", side_effect=wait_for_ack), \
                ThreadPoolExecutor(max_workers=2) as pool:
            self.app.connect_live(self.body)
            stop = pool.submit(self.app.stop_live)
            try:
                self.assertTrue(entered.wait(timeout=2))
                state = pool.submit(self.app.live_state).result(timeout=2)
                self.assertEqual(state["status"], "stopping")
            finally:
                release.set()
            self.assertEqual(stop.result(timeout=2)["status"], "stopped")
        self.assertEqual(self.app.live_state()["status"], "disconnected")
