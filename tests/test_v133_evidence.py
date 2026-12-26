"""Replay the v1.3.2 audit cases through the public CLI, with local synthetic data."""

import gzip
import json
import zipfile

from gtnh_save_inspector import services
from tests._build import gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest, WORLD


class EvidenceTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.a = self.root / "first.json"
        self.b = self.root / "second.json"
        self.world = self.root / "synthetic"
        self.source = ("--world", self.world, "--profile", "2.8.4")
        self.header = gzipped({"Data": {"LevelName": "Audit"}})
        (self.world / "region").mkdir(parents=True)
        (self.world / "level.dat").write_bytes(self.header)

    def place(self, *tiles):
        (self.world / "region" / "r.0.0.mca").write_bytes(build_region({0: list(tiles)}))

    def test_cli_explains_evidence_and_path_migration(self):
        capabilities = self.result("capabilities", "--command", "check")
        self.assertIn("legacy_filter_unverified", capabilities["coverage"]["legacy"])
        self.assertIn("legacy_inventory_unverified", capabilities["coverage"]["legacy"])
        self.assertIn("fields.fields.level", capabilities["formats"]["field_paths"])
        self.assertIn("JSONL", capabilities["formats"]["integer_paths"])

    def plugin(self, label, expression, match="'mID' in te"):
        path = self.root / (label + ".py")
        path.write_text(f"""from gtnh_save_inspector.extractors.base import Extractor
class Custom(Extractor):
    name = {label!r}
    priority = 1
    def matches(self, te): return {match}
    def extract(self, te): return {expression}
""", encoding="utf8")
        return ("--plugin", path)

    def test_n03_a06_old_filters_cannot_certify_rows_they_discarded(self):
        plugin = self.plugin("Levels", "{'level': 1, 'fields.level': int(te['mID'] == 15410)}")
        self.result(*plugin, "scan", "--world", WORLD, "--where", "fields.level=1", "--out", self.a)
        self.result("check", "--snapshot", self.a, "--where", "fields.level=1", "--expect-count", 3)
        self.result("check", "--snapshot", self.a, "--where", "fields.level=1",
                    "--where", "fields.fields.level=1", "--expect-count", 1)
        # Represent what an older writer actually retained. All retained rows
        # satisfy the new condition too, including the vacuous empty case.
        for expression, keep in (("fields.level=1", 0), ("fields.level=1", 1),
                                 ("extra.bundle.box.sub=99", 0), ("extra.note=😀", 0),
                                 ("extra.note!='\0'", 0)):
            with self.subTest(condition=expression, keep=keep):
                doc = json.loads(self.a.read_bytes())
                s = doc["snapshot"]["meta"]["scope"]
                s["tool_version"] = doc["tool_version"] = "1.3.1"
                name = expression.replace("!", "").partition("=")[0]
                s.update(where=[expression], count=keep, selection={
                    "candidates": 3, "available": {name: 3}, "missing": {name: 0}})
                doc["entries"] = doc["entries"][:keep]
                self.b.write_text(json.dumps(doc), encoding="utf8")
                for query in ((), ("--where", expression)):
                    data = self.result("check", "--snapshot", self.b, *query,
                                       "--expect-count", keep, rc=3)
                    self.assertIn("legacy_filter_unverified", data["scope"]["reasons"])
                self.result("diff", "--a", self.b, "--b", self.b, "--strict", "--max-changes", 0, rc=3)

    def test_legacy_simple_conditions_and_unfiltered_readings_still_work(self):
        self.scan("--where", "progress>200", "--out", self.a)
        def old(data):
            data["snapshot"]["meta"]["scope"]["tool_version"] = data["tool_version"] = "1.3.1"
        path = self.edited(self.a, old)
        self.result("check", "--snapshot", path, "--where", "progress>1000", "--expect-count", 1)
        self.result("diff", "--a", path, "--b", path, "--strict", "--max-changes", 0)

    def test_n04_case_insensitive_child_headers_do_not_supply_parent_machines(self):
        self.place()
        child = self.world / "Archive"
        (child / "Region").mkdir(parents=True)
        (child / "LEVEL.DAT").write_bytes(self.header)
        (child / "Region" / "r.0.0.mca").write_bytes(build_region({0: [TILE_ENTITIES[0]]}))
        backup = self.root / "nested.zip"
        with zipfile.ZipFile(backup, "w") as archive:
            for path in self.world.rglob("*"):
                if path.is_file():
                    archive.write(path, "parent/" + path.relative_to(self.world).as_posix())
        for path in (backup, self.world):
            args = ("check", "--world", path, "--profile", "2.8.4", "--machine", 15410)
            self.result(*args, "--expect-count", 1, rc=1)
            self.result(*args, "--expect-count", 0)
            self.result(*args, "--dim", "Archive", "--expect-count", 0, rc=3)
        self.result("check", "--world", child, "--profile", "2.8.4", "--expect-count", 1)

    def test_n04_header_spelling_preserved_and_conflicting_headers_rejected(self):
        backup = self.root / "upper.zip"
        with zipfile.ZipFile(backup, "w") as archive:
            archive.writestr("root/Level.DAT", self.header)
            archive.writestr("root/REGION/r.0.0.mca", build_region({0: [TILE_ENTITIES[0]]}))
        args = ("check", "--world", backup, "--profile", "2.8.4", "--expect-count", 1)
        self.result(*args)
        with zipfile.ZipFile(backup, "a") as archive:
            archive.writestr("root/level.dat", self.header)
        self.assertIn("multiple", self.error(*args)["error"])
        with zipfile.ZipFile(backup, "w") as archive:
            archive.writestr("level.dat", self.header)
            archive.writestr("region/r.0.0.mca", build_region({0: []}))
            archive.writestr("Archive/LEVEL.DAT", self.header)
            archive.writestr("archive/Region/r.0.0.mca", build_region({0: [TILE_ENTITIES[0]]}))
        self.assertIn("ambiguous", self.error(*args)["error"])

    def test_n05_qualified_parent_sees_unreadable_descendant_but_not_sibling(self):
        self.place(dict(TILE_ENTITIES[0], sample={"x": float("nan"), "y": 42}))
        args = ("show", *self.source, "--strict", "--pos", "1,49,1", "--fields")
        for name in ("extra.sample", "fields.extra.sample", "fields.extra.sample.x", "fields.extra"):
            self.assertEqual(self.error(*args, name, rc=3)["reason"], "invalid_fields")
        self.result(*args, "fields.extra.sample.y")

    def test_a01_null_shadows_survive_compact_file_json_and_jsonl(self):
        plugin = self.plugin("Shadow", """{'branch.child': None, 'branch': {'child': te['x']},
                                         'extractor': None, 'unrelated': None}""")
        self.place(dict(TILE_ENTITIES[0], x=9))
        args = (*plugin, "scan", *self.source, "--compact")
        compressed = self.root / "first.gz"
        for path in (self.a, compressed):
            data = self.result(*args, "--out", path)
            for item in (data, services.load_snapshot(path)):
                fields = item["entries"][0]["fields"]
                self.assertIsNone(fields["branch.child"])
                self.assertIsNone(fields["extractor"])
                self.assertNotIn("unrelated", fields)
            check = ("check", "--snapshot", path)
            self.result(*check, "--require-field", "branch.child", rc=1)
            self.result(*check, "--expect", "branch.child=9", rc=3)
            self.result(*check, "--require-field", "extractor", rc=1)
            self.result(*check, "--where", "branch.child=8", "--expect-count", 0, rc=3)
        out, _ = self.invoke(*args, "--jsonl")
        self.assertIsNone(json.loads(out)["fields"]["branch.child"])
        self.b = self.edited(self.a, lambda d: d["entries"][0]["fields"]["branch"].update(child=10))
        self._assert_nested_change(parent_code=0)
        for path in (self.a, self.b):
            doc = json.loads(path.read_bytes())
            doc["tool_version"] = doc["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.2"
            fields = doc["entries"][0]["fields"]
            doc["entries"][0]["fields"] = {k: v for k, v in fields.items() if v is not None}
            path.write_text(json.dumps(doc), encoding="utf8")
        self.result("check", "--snapshot", self.a, "--require-field", "branch.child", rc=3)
        self.result("check", "--snapshot", self.a, "--expect", "branch.child=9", rc=3)
        self.result("check", "--snapshot", self.a, "--expect", "extractor=Shadow", rc=3)
        self.result("check", "--snapshot", self.a, "--require-field", "extractor", rc=3)
        # Old compact files cannot establish whether a separate literal
        # "branch.child" existed on just one side of the comparison.
        self._assert_nested_change(parent_code=3)

    def test_a01_c01_array_literal_cannot_redirect_compact_masks(self):
        plugin = self.plugin("Array", "{'branch[0]': None, 'branch': [te['reading']]}")
        for path, reading in ((self.a, 1), (self.b, 2)):
            self.place(dict(TILE_ENTITIES[0], reading=reading))
            self.result(*plugin, "scan", *self.source, "--compact", "--out", path)
        args = ("diff", "--a", self.a, "--b", self.b, "--strict")
        self.result(*args, "--allow-field", "branch[0]", rc=1)
        self.result(*args, "--ignore", "branch[0]", "--max-changes", 0, rc=1)
        self.result(*args, "--allow-field", "branch")

    def test_a01_removing_a_shadow_changes_the_query_even_when_the_child_is_constant(self):
        plugin = self.plugin("Nullable", "{'a.b': None, 'a': {'b': 9}, 'c': None}")
        self.place(TILE_ENTITIES[0])
        self.result(*plugin, "scan", *self.source, "--out", self.a)
        for key, rc in (("a.b", 1), ("c", 0)):
            changed = self.edited(self.a, lambda d: d["entries"][0]["fields"].pop(key))
            result = self.result("diff", "--a", self.a, "--b", changed, "--max-changes", 0, rc=rc)
            if rc:
                field = result["changes"][0]["fields"]["a.b"]
                self.assertTrue(field["before_present"])
                self.assertFalse(field["after_present"])

    def _assert_nested_change(self, *, parent_code):
        diff = ("diff", "--a", self.a, "--b", self.b, "--strict")
        self.result(*diff, "--allow-field", "branch.child", rc=1)
        self.result(*diff, "--ignore", "branch.child", "--max-changes", 0, rc=1)
        self.result(*diff, "--allow-field", "branch", rc=parent_code)

    def test_a02_generic_pipe_replays_both_builtin_names_and_numeric_source(self):
        pipe = dict(x=1, y=49, z=1, id="BaseMetaPipeEntity", mID=15410, mConnections=3)
        self.place(pipe)
        for selector in ("GTMachine", "GTMachineProfile", "pipe", "15410"):
            self.result("check", *self.source, "--machine", selector, "--expect-count", 1)
            self.result("scan", *self.source, "--machine", selector, "--out", self.a)
            self.result("check", "--snapshot", self.a, "--machine", selector, "--expect-count", 1)
        self.result("scan", *self.source, "--all", "--out", self.a)
        self.place(dict(pipe, mConnections=4))
        self.result("scan", *self.source, "--all", "--out", self.b)
        for selector in ("GTMachine", "GTMachineProfile", "pipe", "15410"):
            self.result("check", "--snapshot", self.a, "--machine", selector, "--expect-count", 0, rc=1)
            self.result("diff", "--a", self.a, "--b", self.b, "--machine", selector,
                        "--strict", "--max-changes", 0, rc=1)
        path = self.edited(self.a, lambda d: d["entries"][0]["fields"].update(machineDisplay="MTEHatchEnergy"))
        self.result("check", "--snapshot", path, "--machine", "MTEHatchEnergy", "--expect-count", 1, rc=3)

    def test_a03_plugin_fields_and_names_cannot_prove_source_coverage(self):
        self.place(*TILE_ENTITIES[:2])
        for label, selector, where, count in (
                ("Meter", "15410", "machineName=MTEEyeOfHarmony", 1),
                ("Meter", "15410", "fields.machineDisplay='Eye of Harmony'", 1),
                ("hatch", "hatch", "machine=hatch", 0)):
            with self.subTest(label=label, where=where):
                if label == "hatch":
                    # Only 15410 is called hatch by the plugin. The source
                    # selector hatch captures ID 40 and excludes 15410.
                    plugin = self.plugin(label, "{}", "te.get('mID') == 15410")
                else:
                    plugin = self.plugin(label, "{'machineName': 'MTEEyeOfHarmony', "
                                                "'machineDisplay': 'Eye of Harmony'}")
                self.result(*plugin, "scan", *self.source, "--all", "--out", self.a)
                self.result(*plugin, "scan", *self.source, "--machine", selector, "--out", self.b)
                flags = ("--where", where, "--expect-count", count)
                self.result("check", "--snapshot", self.a, *flags, rc=1)
                narrowed = self.result("check", "--snapshot", self.b, *flags, rc=3)
                self.assertIn("target_not_covered", narrowed["scope"]["reasons"])
                self.result("check", "--snapshot", self.b, "--machine", selector, *flags)
                if label == "Meter":
                    embedded = self.edited(self.b, lambda d: d["snapshot"]["meta"]["scope"].pop("plugins"))
                    self.result("check", "--snapshot", embedded, *flags, rc=3)

    def test_a04_machine_membership_change_survives_ignore_and_allowlist(self):
        plugin = self.plugin("Meter", "{'value': 1}")
        for path, alias in ((self.a, "CustomCore"), (self.b, "Auxiliary")):
            self.place(dict(TILE_ENTITIES[0], machineName=alias))
            self.result(*plugin, "scan", *self.source, "--all", "--out", path)
        args = ("diff", "--a", self.a, "--b", self.b, "--strict")
        self.result(*args, "--max-changes", 0)
        for name, before in (("CustomCore", True), ("Auxiliary", False)):
            command = (*args, "--machine", name)
            data = self.result(*command, "--max-changes", 0, "--ignore", "value", rc=1)
            change, = data["changes"]
            self.assertTrue(change["selection_changed"])
            self.assertEqual((change["matched_before"], change["matched_after"]), (before, not before))
            self.result(*command, "--allow-field", "value", rc=1)

    def test_a11_signature_only_and_default_scope_must_agree_with_registration(self):
        self.place(dict(TILE_ENTITIES[0], mID=999999))
        self.result("scan", *self.source, "--all", "--out", self.a)
        self.result("check", "--snapshot", self.a, "--machine", "MTEHatchEnergy", "--expect-count", 1, rc=1)
        for key, value in (("machineDisplay", "MTEHatchEnergy"), ("machineClass", "MTEHatchEnergy"),
                           ("machineDisplayZh", "错误机型")):
            path = self.edited(self.a, lambda d: d["entries"][0]["fields"].update({key: value}))
            self._assert_conflict(path, 1)
        self.place(TILE_ENTITIES[1])
        self.result("scan", *self.source, "--all", "--out", self.a)
        path = self.edited(self.a, lambda d: d["snapshot"]["meta"]["scope"].update(include_fallback=False))
        self._assert_conflict(path, 1)
        short = self.edited(path, lambda d: d["entries"][0].update(fields={"mID": 40}))
        self._assert_conflict(short, 1)

    def _assert_conflict(self, path, count):
        report = self.result("check", "--snapshot", path, "--expect-count", count, rc=3)
        self.assertEqual(report["status"], "INCONCLUSIVE")
        self.result("diff", "--a", path, "--b", path, "--strict", "--max-changes", 0, rc=3)

    def test_a13_statistics_candidate_gaps_and_chunk_are_checked(self):
        self.scan("--all", "--out", self.a)
        for edit in (
            lambda s: s["stats"].update(chunks=2),
            lambda s: s["stats"].update(chunks_parsed=0),
            lambda s: s["stats"].update(regions=0),
            lambda s: s["stats"].update(tile_entities=0),
            lambda s: s["stats"].pop("chunks_parsed"),
            lambda s: s["stats"].pop("chunks_skipped"),
            lambda s: s.update(limit=1),
            lambda s: s.update(top=1),
            lambda s: s.update(page_limit=1),
            lambda s: s.update(total_count=1),
            lambda s: s["selection"].update(invalid_fields=["progress"]),
            lambda s: s["selection"].update(invalid_fields="progress"),
        ):
            path = self.edited(self.a, lambda d: edit(d["snapshot"]["meta"]["scope"]))
            self._assert_conflict(path, 4)
        path = self.edited(self.a, lambda d: d["entries"][0].update(chunk=[1, 0]))
        self._assert_conflict(path, 4)
        path = self.edited(self.a, lambda d: d["snapshot"]["meta"].update(dims=["DIM1"]))
        self._assert_conflict(path, 4)
        negative = self.edited(self.a, lambda d: d["entries"][0].update(chunk=[-1, -2], pos=[-1, 49, -17]))
        self.result("check", "--snapshot", negative, "--expect-count", 4)

    def test_a13_duplicate_keys_are_rejected_in_both_orders_even_when_compressed(self):
        self.scan("--machine", 15410, "--out", self.a)
        text = json.dumps(json.loads(self.a.read_bytes()))
        for pair in ("0, \"progress\": 29178", "29178, \"progr\\u0065ss\": 0"):
            raw = text.replace('"progress": 29178', '"progress": ' + pair).encode()
            for encoded in (raw, gzip.compress(raw)):
                self.b.write_bytes(encoded)
                err = self.error("check", "--snapshot", self.b, "--expect", "progress=29178")
                self.assertIn("duplicate JSON key", err["error"])
                self.error("diff", "--a", self.a, "--b", self.b, "--strict", "--max-changes", 0)
