"""Input validation for both AI subprocess calls and in-process CLI clients."""

import contextlib
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from gtnh_save_inspector import config, services
from gtnh_save_inspector.cli import main as cli
from gtnh_save_inspector.filters import parse_where
from gtnh_save_inspector.machines import set_active_profile, set_global_profile


WORLD = str(Path(__file__).parent / "fixtures" / "world")


class CliInputValidationTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = mock.patch.dict(os.environ, GTNH_INSPECTOR_CONFIG=str(self.root / "config.json"),
                              GTNH_INSPECTOR_PLUGINS="")
        env.start()
        self.addCleanup(env.stop)
        self.addCleanup(set_active_profile, None)
        self.addCleanup(set_global_profile, None)

    def invalid(self, *args, flag=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = cli.main([*args, "--json"])
        self.assertEqual(code, 2, (args, out.getvalue()[:250], err.getvalue()))
        self.assertEqual(out.getvalue(), "")
        payload = json.loads(err.getvalue())
        self.assertEqual(payload["code"], 2)
        if flag:
            self.assertIn(flag, payload["error"])
        return payload

    def test_explicit_empty_option_does_not_select_a_default(self):
        config.save({"world": WORLD, "saves": WORLD, "profile": "2.8.4"})
        cases = [
            ("check", "--snapshot"), ("check", "--world"), ("check", "--profile"),
            ("scan", "--world"), ("scan", "--dim"), ("worlds", "--dir"),
            ("show", "--pos", "1,49,1", "--world"), ("machines", "--profile"),
        ]
        with mock.patch.object(services, "scan") as scan, mock.patch.object(services, "list_worlds") as worlds:
            for *command, flag in cases:
                for suffix in ("=", "=  "):
                    with self.subTest(command=command, flag=flag, suffix=suffix):
                        self.invalid(*command, flag + suffix, flag=flag)
            self.invalid("scan", "--dim", "0", "--dim", "", flag="--dim")
            self.invalid("--no-config", "check", "--snapshot=", flag="--snapshot")
            scan.assert_not_called()
            worlds.assert_not_called()

    def test_malformed_settings_only_block_commands_that_inherit_them(self):
        for key, bad, args in (
            ("world", [WORLD], ("check", "--expect-count", "0", "--report", str(self.root / "check.json"))),
            ("world", True, ("scan",)), ("world", 7, ("show", "--pos", "1,49,1")),
            ("saves", ["invalid"], ("worlds",)), ("profile", {"pack": "2.8.4"}, ("machines",)),
            ("java", 1, ("probe", "dump", "--pid", "99")), ("pid", True, ("probe", "watch")),
            ("pid", "oops", ("probe", "watch")), ("pid", [], ("probe", "watch")),
        ):
            with self.subTest(key=key, bad=bad), mock.patch("gtnh_save_inspector.live.attach_agent") as attach:
                config.save({key: bad})
                self.invalid(*args, flag=key)
                attach.assert_not_called()
        config.save({"world": [WORLD], "profile": 3, "pid": [], "saves": 14})
        for options in (["--profile", "auto"], ["--no-config"]):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                code = cli.main(["check", "--world", WORLD, *options, "--expect-count", "3", "--json"])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out.getvalue())["status"], "PASS")

    def test_invalid_pid_or_java_cannot_reach_an_attach(self):
        config.save({"java": "saved-java", "pid": "auto"})
        with mock.patch("gtnh_save_inspector.live.attach_agent") as attach, \
                mock.patch("gtnh_save_inspector.live.findgame.find_game_pid") as discover:
            for pid in ("", "abc", "0", "-5", "2147483648", "1.5", "1_2"):
                with self.subTest(pid=pid):
                    self.invalid("probe", "dump", "--pid", pid, flag="--pid")
            self.invalid("config", "set", "pid", "1_2", flag="pid")
            self.assertEqual(config.load()["pid"], "auto")
            for value in ("", "  "):
                self.invalid("probe", "dump", "--java", value, flag="--java")
            self.invalid("probe", "watch", "--pid", "auto", "--where", "a>b", flag="--where")
            discover.assert_not_called()
            attach.assert_not_called()

    def test_inequalities_require_numeric_finite_thresholds(self):
        for rhs in ("NaN", "-inf", "+Infinity", "1e999", "-1e999", "50%", "max", "true", "'0'"):
            with self.subTest(rhs=rhs):
                with self.assertRaisesRegex(ValueError, "--where"):
                    parse_where("progress>" + rhs)
        for rule in ("progress!=NaN", "progress=inf", "progress<=-Infinity", "progress>=1e309"):
            with self.subTest(rule=rule):
                with self.assertRaisesRegex(ValueError, "finite"):
                    parse_where(rule)
        self.assertEqual(parse_where("progress>=-1.2e3"), ("progress", ">=", -1200.0))
        self.assertEqual(parse_where('label="NaN"'), ("label", "=", "NaN"))
        self.assertEqual(parse_where("label!='Infinity'"), ("label", "!=", "Infinity"))
        self.assertEqual(parse_where("label='a<b'"), ("label", "=", "a<b"))
        self.assertEqual(parse_where("active=true"), ("active", "=", True))

    def test_bad_thresholds_cannot_pass_a_zero_count_assertion(self):
        with mock.patch.object(services, "scan") as scan, \
                mock.patch("gtnh_save_inspector.live.attach_agent") as attach:
            self.invalid("check", "--world", WORLD, "--where", "progress>max",
                         "--expect-count", "0", flag="--where")
            self.invalid("check", "--world", WORLD, "--expect", "progress<1e999", flag="--expect")
            self.invalid("probe", "watch", "--pid", "99", "--until", "progress>50%",
                         "--require-match", flag="--until")
            scan.assert_not_called()
            attach.assert_not_called()
