"""AI-facing controls for offline selectors, values, reports and discovery."""

import json

from gtnh_save_inspector import services
from gtnh_save_inspector.live.convert import agent_filter
from gtnh_save_inspector.machines import registry
from tests._build import gzipped
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest, WORLD


class CliAuditTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.world = self.root / "machines"
        self.region = self.world / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (self.world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Selection"}}))
        self.source = ("--world", self.world, "--profile", "2.8.4")
        self.a, self.b = self.root / "one.json", self.root / "two.json"
        self.report = self.root / "report.json"

    def place(self, *numbers, value=29178):
        entries = [dict(id="BaseMetaTileEntity", mID=mid, mProgresstime=value if mid == 10 else 29178,
                        x=i, y=49, z=1) for i, mid in enumerate(numbers)]
        self.region.write_bytes(build_region({0: entries}))

    def test_f16_id_lists_and_punctuation_never_turn_into_a_substring(self):
        self.place(40, 15410, 140)
        self.result("scan", *self.source, "--all", "--strict", "--out", self.a)
        for source in (self.source, ("--snapshot", self.a)):
            for token in ("154,10", "154, 10", "154，10", "4_0", "+40", "−40", "4 0", "4.0", "40,", ",40"):
                with self.subTest(token=token, source=source):
                    message = self.error("check", *source, "--machine", token, "--expect-count", 1)
                    self.assertIn("--machine", message["error"])
            for target in ("154", "10"):
                self.result("check", *source, "--machine", target, "--expect-count", 1, rc=1)
            for target in ("40", "15410", "MTEEyeOfHarmony", "EyeOfHarmony"):
                self.result("check", *source, "--machine", target, "--expect-count", 1)
        self.assertEqual(agent_filter("154,10"), "#154,#10")
        for n, path in enumerate((self.a, self.b)):
            self.place(15410, 10, value=n)
            self.result("scan", *self.source, "--all", "--strict", "--out", path)
        diff = ("diff", "--a", self.a, "--b", self.b, "--strict", "--max-changes", 0)
        self.error(*diff, "--machine", "154,10")
        self.result(*diff, "--machine", "10", rc=1)
        self.result(*diff, "--machine", "15410")
        self.place()
        self.error("scan", *self.source, "--machine", "154,10", "--strict")
        self.result("scan", *self.source, "--strict", "--out", self.a)
        self.error("check", "--snapshot", self.a, "--machine", "154,10", "--expect-count", 0)
        self.error("diff", "--a", self.a, "--b", self.a, "--machine", "154,10", "--strict")

    def test_f16_ambiguous_selector_in_a_saved_scope_is_unverified(self):
        self.place(15410)
        doc = self.result("scan", *self.source, "--machine", "15410", "--strict")
        doc["tool_version"] = "1.3.4"
        doc["snapshot"]["meta"]["scope"].update(tool_version="1.3.4", machine="154,10")
        self.a.write_text(json.dumps(doc), "utf8")
        result = self.result("check", "--snapshot", self.a, "--expect-count", 1, rc=3)
        self.assertIn("legacy_filter_unverified", result["scope"]["reasons"])

    def test_f17_invalid_operands_never_pass_as_text(self):
        self.place(15410)
        for value in ("29,178", "29，178", "29 178", "29178e+O", "29178eN", "29178eＯ",
                      "29178.0.0", "29l78", "29178.0O", "29_178O", "29178e+", "29_178", "29'178"):
            for args in (("--expect", f"progress!={value}"),
                         ("--where", f"fields.progress={value}", "--expect-count", 0)):
                with self.subTest(value=value, args=args):
                    self.error("check", *self.source, *args, "--report", self.report)
                    report = json.loads(self.report.read_bytes())
                    self.assertEqual((report["status"], report["exit_code"]), ("ERROR", 2))
        for value in ("29178", "+29178", "2.9178e4", "29178.0"):
            self.result("check", *self.source, "--expect", f"progress!={value}", rc=1)
            self.result("check", *self.source, "--where", f"progress={value}", "--expect-count", 0, rc=1)
            self.result("check", *self.source, "--expect", f"progress={value}")
        self.region.write_bytes(build_region({0: [dict(id="BaseMetaTileEntity", mID=15410, x=1, y=49, z=1,
                                                        note="29,178", code="29178e+O", pack="2.8.4")]}))
        self.result("check", *self.source, "--expect", 'extra.note="29,178"', "--expect", 'extra.code="29178e+O"',
                    "--expect", "extra.pack=2.8.4")

    def test_o09_compatibility_entries_have_common_but_no_dedicated_schema(self):
        for pack, mid, total in (("2.8.4", 2741, 21), ("2.9.0", 28001, 115)):
            profile = registry().profile_named(pack)
            extras = [m for m in services.machine_catalog(pack) if m.get("compatibility_only")]
            ids = {int(i) for i in profile._id_names if profile.machine_for_id(int(i)) is None}
            self.assertEqual(len(extras), total)
            self.assertEqual({m["ids"][0] for m in extras}, ids)
            for item in extras:
                self.assertEqual(item["label"], profile._id_names[str(item["ids"][0])])
                self.assertEqual(item["ids_by_pack"], {pack: item["ids"]})
                self.assertFalse(item["class"])
            args = ("machines", "--profile", pack, "--query", mid, "--schema")
            item, = self.result(*args, "--field", "mID,active,progress")
            self.assertTrue(item["compatibility_only"])
            self.assertEqual({f["name"] for f in item["fields"]}, {"mID", "active"})
            self.assertEqual(item["missing_fields"], ["progress"])
            self.assertIn("registration only", self.invoke(*args)[0])
            self.place(mid)
            self.result("check", "--world", self.world, "--profile", pack, "--machine", mid,
                        "--expect", f"machineName={item['label']}")
            registered, = self.result("machines", "--profile", pack, "--query", 15410, "--schema")
            self.assertFalse(registered.get("compatibility_only"))
            self.assertTrue(registered["class"])
            self.assertEqual(self.result("machines", "--profile", pack, "--query", 999999, "--schema"), [])

    def test_o13_parser_errors_cannot_reuse_or_overwrite_a_pass(self):
        base = ("check", "--world", WORLD, "--machine", 15410)
        accepted = self.result(*base, "--expect-count", 1, "--report", self.report)
        self.assertEqual(accepted["status"], "PASS")
        original = self.report.read_bytes()
        for flag in (("--report", self.report), (f"--report={self.report}",)):
            args = (*base, "--expect-count", "1_0", *flag)
            diagnostic = self.error(*args)
            self.assertEqual((diagnostic["status"], diagnostic["reason"], diagnostic["exit_code"]),
                             ("ERROR", "argument_error", 2))
            self.assertIs(diagnostic["report_written"], False)
            self.assertIn("no report written", self.invoke(*args, rc=2)[1])
            self.assertEqual(self.report.read_bytes(), original)
        # After full parsing the output path can be checked and a new
        # report safely committed, even if the assertion itself fails.
        self.error(*base, "--expect", "progress!=29,178", "--report", self.report)
        self.assertEqual(json.loads(self.report.read_bytes())["status"], "ERROR")
        failed = self.result(*base, "--expect-count", 2, "--report", self.report, rc=1)
        self.assertEqual(failed, json.loads(self.report.read_bytes()))
        self.assertEqual(failed["status"], "FAIL")
