"""CLI evidence for numeric readings, inventory summaries and raw byte arrays."""

import json
from unittest.mock import patch

from tests._build import Raw, gzipped, nbt_root
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


def write(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def old_version(data, version="1.3.3"):
    data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = version
    for row in data["entries"]:
        for key in ("preview_kinds", "byte_paths", "byte_count"):
            row.pop(key, None)
    return data["entries"][0]["fields"]


class ValueEvidenceTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.world = self.root / "values"
        self.region = self.world / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (self.world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Values"}}))
        self.source = ("--world", self.world, "--profile", "2.8.4", "--all")
        self.a, self.b = self.root / "a.json", self.root / "b.json"

    def place(self, entity):
        self.region.write_bytes(build_region({0: [entity]}))

    def compare(self, a, b, *args, rc=0):
        return self.result("diff", "--a", a, "--b", b, "--strict", "--max-changes", 0, *args, rc=rc)

    def test_h06_unrelated_plugin_cannot_disable_reconstruction_of_idle_time(self):
        plugin = self.root / "Meter.py"
        plugin.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Meter(Extractor):
    name = "Meter"
    priority = 1
    def matches(self, te): return te.get("id") == "aux:meter"
    def extract(self, te): return {"value": 3}
""", encoding="utf-8")
        base = 1 << 60
        for path, step in ((self.a, 1), (self.b, 2)):
            entity = dict(TILE_ENTITIES[0], mTotalRunTime=Raw(4, base + step), mLastWorkingTick=float(base))
            self.place(entity)
            data = self.result("--plugin", plugin, "scan", *self.source, "--strict")
            self.assertTrue(data["snapshot"]["meta"]["scope"]["plugins"])
            self.assertNotIn("extractor", data["entries"][0])
            fields = old_version(data, "1.3.2")
            fields["idleSinceStop"] = 0.0
            write(path, data)
            check = ("check", "--snapshot", path)
            self.result(*check, "--expect", "idleSinceStop=0", rc=1)
            self.result(*check, "--dim", 0, "--where", "idleSinceStop=0", "--expect-count", 0)
            self.result(*check, "--expect", f"idleSinceStop={step}")
            self.assertEqual(json.loads(path.read_bytes())["entries"][0]["fields"]["idleSinceStop"], 0)
        diff = self.compare(self.a, self.b, "--ignore", "totalRun", rc=1)
        self.assertEqual(diff["changes"][0]["fields"]["idleSinceStop"]["delta"], 1)

    def test_h08_lowercase_inventory_hides_empty_or_nonempty_counts_in_old_files(self):
        for slots, used, count in ((0, 0, 0), (1, 1, 1), (3, 2, 20)):
            summary = dict(slots=slots, slotsUsed=used, itemCount=count)
            for path, stacks, actual in ((self.a, [{"Count": 5}, {"Count": 3}], 8),
                                          (self.b, [{"Count": 2}], 2)):
                self.place(dict(TILE_ENTITIES[1], Inventory=(10, stacks), inventory=summary))
                data = self.result("scan", *self.source, "--strict", "--out", path)
                self.result("check", *self.source, "--expect", f"inventory.itemCount={actual}")
                self.result("check", "--snapshot", path, "--expect", f"inventory.itemCount={count}", rc=1)
                old_version(data, "1.3.2")["inventory"] = summary
                old = path.with_suffix(".old.json")
                write(old, data)
                check = ("check", "--snapshot", old)
                evidence = self.result(*check, "--expect", f"inventory.itemCount={count}", rc=3)
                self.assertIn("legacy_inventory_unverified", evidence["scope"]["reasons"])
                self.result(*check, "--where", f"inventory.itemCount={actual}", "--expect-count", 0, rc=3)
                self.result(*check, "--expect", "mID=40")
            self.compare(self.a, self.b, rc=1)
            self.compare(self.a.with_suffix(".old.json"), self.b.with_suffix(".old.json"), rc=3)

    def test_h08_an_old_retained_filter_cannot_certify_the_wrong_source(self):
        self.place(TILE_ENTITIES[1])
        data = self.result("scan", *self.source, "--where", "inventory.itemCount>=8")
        old_version(data, "1.3.2")
        write(self.a, data)
        report = self.result("check", "--snapshot", self.a, "--expect-count", 1, rc=3)
        self.assertIn("legacy_filter_unverified", report["scope"]["reasons"])

    def test_h10_stdout_file_report_and_jsonl_preserve_byte_type(self):
        text = "b'AB'"
        condition = 'stored.token="b\'AB\'"'
        for name, token in (("bytes", Raw(7, b"AB")), ("dict", {"hex": "4142"}), ("text", text)):
            self.place(dict(TILE_ENTITIES[0], **{"stored.token": token}))
            path = self.root / f"{name}.json"
            stdout = self.root / f"{name}.stdout.json"
            data = self.result("scan", *self.source, "--strict", "--out", path, "--safe-integers")
            write(stdout, data)
            jsonl, err = self.invoke("scan", *self.source, "--jsonl", "--safe-integers", "--strict")
            self.assertFalse(err)
            row = data["entries"][0]
            self.assertEqual(json.loads(jsonl), row)
            self.assertEqual(json.loads(path.read_bytes())["entries"][0], row)
            self.assertEqual(row.get("byte_paths", []), [["stored", "token"]] if name == "bytes" else [])
            self.compare(path, stdout)
            for origin in (self.source, ("--snapshot", path), ("--snapshot", stdout)):
                code = 0 if name == "text" else 1
                report = self.root / "check.json"
                result = self.result("check", *origin, "--expect", condition, "--report", report, rc=code)
                self.assertEqual(json.loads(report.read_bytes()), result)
                sample = result["evidence"]["machines"][0]
                self.assertEqual(sample.get("byte_paths", []), [["stored.token"]] if name == "bytes" else [])
                self.result("check", *origin, "--where", condition, "--expect-count", 1, rc=code)
        for suffix in (".json", ".stdout.json"):
            raw = self.root / ("bytes" + suffix)
            self.compare(raw, self.root / ("text" + suffix), rc=1)
            other = self.root / ("dict" + suffix)
            diff = self.compare(raw, other, rc=1)
            change = diff["changes"][0]["fields"]["stored.token.__type__"]
            self.assertEqual((change["before"], change["after"]), ("byte_array", "compound"))
            self.compare(other, raw, rc=1)
            self.compare(raw, other, "--ignore", "stored.token")
            self.result("diff", "--a", raw, "--b", other, "--strict", "--allow-field", "stored.token")

    def test_h10_grouping_preserves_types_at_the_value_and_in_a_container(self):
        values = (Raw(7, b"AB"), {"hex": "4142"}, "b'AB'", Raw(7, b"AB"))
        self.region.write_bytes(build_region({0: [
            dict(TILE_ENTITIES[0], x=x, **{"stored.token": token})
            for x, token in enumerate(values)
        ]}))
        for name, path in (("stored.token", ["value"]), ("fields.stored", ["value", "token"])):
            args = ("scan", *self.source, "--group-by", name, "--strict")
            groups = self.result(*args)["groups"]
            self.assertEqual([g["count"] for g in groups], [2, 1, 1])
            self.assertEqual(groups[0]["byte_paths"], [path])
            self.assertNotIn("byte_paths", groups[1])
            self.assertNotIn("byte_paths", groups[2])
            output, _ = self.invoke(*args)
            self.assertEqual(output.count("byte_paths="), 1)

    def test_h10_paths_keep_literal_segments_list_indices_and_projections(self):
        self.place(dict(TILE_ENTITIES[0], **{"stored.a.b": (7, [b"A", b""]), "stored.c": Raw(7, b"C")}))
        scan = self.result("scan", *self.source, "--strict", "--fields", "stored.a.b")
        row = scan["entries"][0]
        self.assertEqual(row["byte_paths"], [["stored", "a.b", 0], ["stored", "a.b", 1]])
        self.assertEqual(row["byte_count"], 2)
        self.assertEqual(row["fields"]["stored"]["a.b"], [{"hex": "41"}, {"hex": ""}])
        result = self.result("check", *self.source, "--require-field", "fields.stored.a.b")
        self.assertEqual(result["evidence"]["machines"][0]["byte_paths"],
                         [["fields.stored.a.b", 0], ["fields.stored.a.b", 1]])
        self.result("scan", *self.source, "--strict", "--out", self.a)
        for invalid in (None, [], [["stored", "c"]] * 3, [["stored", "a.b", True]],
                        [["stored", "a.b", -1]], [["stored.c"]]):
            data = json.loads(self.a.read_bytes())
            row = data["entries"][0]
            if invalid is None:
                del row["byte_paths"]
            else:
                row["byte_paths"] = invalid
                if invalid:
                    row["byte_count"] = len(invalid)
            write(self.b, data)
            self.error("check", "--snapshot", self.b, "--expect-count", 1)

    def test_h10_old_repr_text_and_complete_hex_previews_require_type_evidence(self):
        self.place(dict(TILE_ENTITIES[0], **{"stored.token": Raw(7, b"AB")}))
        data = self.result("scan", *self.source, "--strict")
        fields = old_version(data)
        fields["stored"]["token"] = "b'AB'"
        write(self.a, data)
        for flags in (("--expect", 'stored.token="b\'AB\'"'), ("--require-field", "stored.token.hex"),
                      ("--where", 'stored.token="b\'AB\'"', "--expect-count", 1)):
            result = self.result("check", "--snapshot", self.a, *flags, rc=3)
            self.assertIn("legacy_bytes_unverified", result["scope"]["reasons"])
        self.result("check", "--snapshot", self.a, "--expect", "progress=29178")
        self.compare(self.a, self.a, rc=3)
        for raw in (b"", b"AB"):
            self.place(dict(TILE_ENTITIES[0], experiment=Raw(7, raw)))
            data = self.result("scan", *self.source, "--strict", "--out", self.a)
            self.compare(self.a, self.a)
            old_version(data)
            write(self.b, data)
            self.compare(self.b, self.b, rc=3)

    def test_h10_removing_both_writer_stamps_cannot_turn_old_bytes_into_text(self):
        self.place(dict(TILE_ENTITIES[0], **{"stored.token": Raw(7, b"AB")}))
        data = self.result("scan", *self.source, "--strict")
        old_version(data)["stored"]["token"] = "b'AB'"
        scope = data["snapshot"]["meta"]["scope"]
        for top, inner in ((True, False), (False, True), (False, False)):
            for target, keep in ((data, top), (scope, inner)):
                if keep:
                    target["tool_version"] = "1.3.3"
                else:
                    target.pop("tool_version", None)
            write(self.a, data)
            result = self.result("check", "--snapshot", self.a, "--expect", 'stored.token="b\'AB\'"', rc=3)
            reason = "legacy_bytes_unverified" if top or inner else "scope_conflict"
            self.assertIn(reason, result["scope"]["reasons"])
            self.result("check", "--snapshot", self.a, "--expect", "progress=29178",
                        rc=0 if top or inner else 3)
            self.compare(self.a, self.a, rc=3)

    def test_h10_distinct_legacy_values_prove_change_only_with_a_common_writer(self):
        self.place(dict(TILE_ENTITIES[0], **{"stored.token": Raw(7, b"AB")}))
        stdout = self.result("scan", *self.source, "--strict", "--out", self.a)
        file = json.loads(self.a.read_bytes())
        a = old_version(file)
        b = old_version(stdout)
        b["stored"]["token"] = "b'AB'"
        write(self.a, file)
        write(self.b, stdout)
        self.result("check", "--snapshot", self.a, "--expect", 'stored.token="b\'AB\'"', rc=1)
        self.compare(self.a, self.b, rc=3)
        other = self.root / "other.json"
        for doc, fields, value, original in (
            (file, a, "b'AB'", self.a), (stdout, b, {"hex": "4142"}, self.b),
        ):
            fields["stored"]["token"] = value
            write(other, doc)
            self.compare(original, other, rc=1)
            self.compare(other, original, rc=1)

    def test_x05_numeric_underscores_are_invalid_input_and_quoted_text_is_exact(self):
        self.place(TILE_ENTITIES[0])
        for condition in ("progress=29178_", "progress=29__178", "progress>=29178e_0",
                          "progress>=_", "progress!=_29178", "progress=29_178",
                          "progress!=1e+", "progress!=1E", "progress!=.1e--5", "progress=2e1.5"):
            for flag in ("--where", "--expect"):
                with self.subTest(condition=condition, flag=flag):
                    path = self.root / "report.json"
                    self.error("check", *self.source, flag, condition, "--report", path)
                    report = json.loads(path.read_bytes())
                    self.assertEqual((report["status"], report["exit_code"]), ("ERROR", 2))
        self.result("check", *self.source, "--expect", 'progress="29178_"', rc=1)
        self.result("check", *self.source, "--expect", "progress=2.9178e4")
        self.place(dict(TILE_ENTITIES[0], note="1e+", pack="2.8.4"))
        self.result("check", *self.source, "--expect", 'extra.note="1e+"', "--expect", "extra.pack=2.8.4")

    def test_x05_numeric_options_and_coordinates_do_not_silently_drop_underscores(self):
        self.place(TILE_ENTITIES[0])
        self.result("scan", *self.source, "--out", self.a, "--strict")
        for args in (("check", *self.source, "--expect-count", "0_1"),
                     ("check", *self.source, "--pos", "0_1,49,1"),
                     ("check", *self.source, "--box", "0,0,0,1,4_9,1"),
                     ("scan", *self.source, "--limit", "1_0"),
                     ("diff", "--a", self.a, "--b", self.a, "--max-changes", "0_0")):
            with self.subTest(args=args):
                self.error(*args)
        with patch("gtnh_save_inspector.cli.main.cmd_probe_watch") as watch:
            error = self.error("probe", "watch", "--pid", "1", "--timeout", "1_0.5")
            self.assertIn("--timeout", error["error"])
            watch.assert_not_called()
        self.result("check", *self.source, "--pos", "1,49,1", "--expect-count", "1")

    def test_x06_lowercase_summary_must_be_internally_consistent(self):
        hatch = {k: v for k, v in TILE_ENTITIES[1].items() if k != "Inventory"}
        for slots, used, count in ((1, 1, 0), (1, 0, 2), (2, 2, 1), (1, 2, 2), (1, -1, 0), (0, 0, 0)):
            self.place(dict(hatch, inventory=dict(slots=slots, slotsUsed=used, itemCount=count)))
            rc = 0 if (slots, used, count) == (0, 0, 0) else 3
            report = self.result("check", *self.source, "--expect", "inventory.itemCount=0", rc=rc)
            if rc:
                self.assertIn("invalid_fields", report["scope"]["reasons"])
        data = self.result("scan", *self.source, "--strict")
        old_version(data)["inventory"].update(slots=1, slotsUsed=1)
        write(self.a, data)
        self.result("check", "--snapshot", self.a, "--expect", "inventory.itemCount=0", rc=3)

    def test_x06_duplicate_nbt_key_must_not_overwrite_a_count_with_zero(self):
        with patch("tests.test_region.nbt_root", lambda raw: nbt_root(raw).replace(b"C0unt", b"Count")):
            self.place(dict(TILE_ENTITIES[1], Inventory=(10, [{"Count": 8, "C0unt": 0}])))
        for args in (("--expect", "inventory.itemCount=0"), ("--expect-count", 0)):
            report = self.result("check", *self.source, *args, rc=3)
            self.assertIn("parse_errors", report["scope"]["reasons"])
        self.place(dict(TILE_ENTITIES[1], Inventory=(10, [{"Count": 0}])))
        data = self.result("scan", *self.source, "--strict")
        self.result("check", *self.source, "--expect", "inventory.itemCount=0")
        old_version(data)
        write(self.a, data)
        self.result("check", "--snapshot", self.a, "--expect", "inventory.itemCount=0", rc=3)

    def test_x06_an_empty_big_integer_is_not_a_signed_zero_byte(self):
        for raw, rc in ((b"", 3), (b"\x00", 0), (b"\x01", 1)):
            self.place(dict(TILE_ENTITIES[0], eyeOfHarmonyOutputoutputEU_BigInt=Raw(7, raw)))
            self.result("check", *self.source, "--expect", "outputEU=0", rc=rc)
            args = ("show", "--world", self.world, "--pos", "1,49,1", "--strict", "--fields", "outputEU")
            if rc == 3:
                self.assertEqual(self.error(*args, rc=3)["reason"], "invalid_fields")
            else:
                data = self.result("scan", *self.source, "--out", self.a, "--strict")
                self.result("check", "--snapshot", self.a, "--expect", "outputEU=0", rc=rc)
                self.assertEqual(self.result(*args)["fields"]["outputEU"], raw[0])
                old_version(data)
                write(self.b, data)
                self.result("check", "--snapshot", self.b, "--expect", "outputEU=0", rc=3 if rc == 0 else 1)
                self.compare(self.b, self.b, rc=3 if rc == 0 else 0)
