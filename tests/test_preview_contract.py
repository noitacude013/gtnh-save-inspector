"""Independent equality, namespace and evidence checks at the preview boundary."""

import json
import unittest

from gtnh_save_inspector.cli.selection import group_rows
from gtnh_save_inspector.core.equality import same_value, value_key
from gtnh_save_inspector.core.preview import fingerprint
from gtnh_save_inspector.filters import resolve_field
from gtnh_save_inspector.measurements import DecimalReading
from tests._build import Raw, gzipped
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest
from tests.test_v132_live import LiveProbeCase, frame
from tests.test_v134_live import runtime


def decimal(text):
    return DecimalReading({"$decimal": text})


class EqualityContract(unittest.TestCase):
    def test_business_qualifier_never_resolves_to_row_metadata(self):
        row = {"chunk_modified": True, "fields.chunk_modified": -1,
               "fields": {"chunk_modified": 42, "fields.chunk_modified": 84}}
        self.assertIs(resolve_field(row, "chunk_modified"), True)
        for name, expected in (("fields.chunk_modified", 42), ("fields.fields.chunk_modified", 84)):
            self.assertEqual(resolve_field(row, name), expected)
            self.assertEqual(group_rows([row], name)["groups"], [{"value": expected, "count": 1}])

    def test_equalities_do_not_depend_on_storage_or_preview_position(self):
        for left, right, equal in (
            (1, 1.0, True), (0, -0.0, True), (1, True, False), ("1", 1, False),
            (2**60, float(2**60), True), (2**60 + 1, float(2**60), False),
            (-2**63, float(-2**63), True), (2**63, float(2**63), False),
            (0.1, decimal("0.1000"), True), (decimal("1.0"), 1, True),
            (decimal("1E+45"), 10**45, True), (decimal("1E+2000000000"), decimal("10E+1999999999"), True),
            (decimal("1.00000000000000000000000000001"), decimal("1.00000000000000000000000000002"), False),
            (decimal("0"), {"$decimal": "0"}, False), (b"AB", {"hex": "4142"}, False),
            (b"AB", bytearray(b"AB"), True),
        ):
            for wrap in (lambda v: v, lambda v: {"name": [{"child": v}]}):
                a, b = wrap(left), wrap(right)
                with self.subTest(a=a, b=b, equal=equal):
                    self.assertEqual(same_value(a, b), equal)
                    self.assertEqual(value_key(a) == value_key(b), equal)
                    self.assertEqual(fingerprint(a) == fingerprint(b), equal)
                    rows = [{"fields": {"v": value}} for value in (a, b)]
                    groups = group_rows(rows, "v")["groups"]
                    self.assertEqual([g["count"] for g in groups], [2] if equal else [1, 1])


def box(value, pad=8):
    return {**{str(i): 0 for i in range(pad)}, "z": value}


class LiveNumericContract(LiveProbeCase):
    def test_verified_decimal_and_counter_across_the_preview_boundary(self):
        for pad in (7, 8):
            base = self.root / "baseline.json"
            for value, rc in ((1, 0), ({"$decimal": "1.00"}, 0), ({"$decimal": "1.000000000000000001"}, 1)):
                row = runtime(15410, "tectech.thing.metaTileEntity.multi.MTEEyeOfHarmony")
                row["fields"]["box"] = box(value, pad)
                self.frames = [frame(row)]
                self.probe("--machine", 15410, mode="dump")
                if value == 1:
                    base.write_bytes(self.snapshot.read_bytes())
                self.result("check", "--snapshot", self.snapshot, "--expect", "extra.box.z=1",
                            rc=rc if pad == 7 else 3)
                for a, b in ((base, self.snapshot), (self.snapshot, base)):
                    opts = ("diff", "--strict", "--a", a, "--b", b)
                    self.result(*opts, "--max-changes", 0, rc=rc)
                    self.result(*opts, "--allow-field", "extra.box.z.$decimal", rc=rc)
                    self.result(*opts, "--allow-field", "extra.box")


class PreviewContract(CommandTest):
    def setUp(self):
        super().setUp()
        world = self.root / "world"
        self.region = world / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Contract"}}))
        self.source = ("--world", world, "--profile", "2.8.4", "--all", "--strict")
        self.a, self.b = self.root / "a.json", self.root / "b.json"

    def place(self, *values):
        rows = [dict(id="gregtech:gt.blockmachines", x=i, y=49, z=1, mID=15410, box=v)
                for i, v in enumerate(values, 1)]
        self.region.write_bytes(build_region({0: rows}))

    def capture(self, path, value):
        self.place(value)
        return self.result("scan", *self.source, "--out", path)

    def compare(self, a, b, *args, rc):
        return self.result("diff", "--strict", "--a", a, "--b", b, *args, rc=rc)

    def test_display_limit_does_not_change_strict_diff_or_grouping(self):
        for pad in (7, 8):
            for build in (lambda v: box(v, pad), lambda v: box({"list": {"leaf": v}}, pad),
                          lambda v: (6 if type(v) is float else 3, [0] * pad + [v])):
                first, same, different = map(build, (1, 1.0, 2))
                self.place(first, same, different)
                groups = self.result("scan", *self.source, "--group-by", "fields.extra.box")["groups"]
                self.assertEqual([g["count"] for g in groups], [2, 1])
                self.capture(self.a, first)
                for value, rc in ((same, 0), (different, 1)):
                    self.capture(self.b, value)
                    for a, b in ((self.a, self.b), (self.b, self.a)):
                        data = self.compare(a, b, "--max-changes", 0, rc=rc)
                        self.assertEqual(data["count"], rc)
                        if pad == 8:
                            self.assertEqual(data["comparison"]["preview_equality"], "numeric-v1")
                self.compare(self.a, self.b, "--allow-field", "extra.box", rc=0)

    def test_hidden_counter_and_byte_types_still_distinguish_changes(self):
        for before, after in (
            (Raw(4, 2**60 + 1), float(2**60)),
            (Raw(7, b"AB"), {"hex": "4142", "length": 2}),
            (1, "1"),
        ):
            for pad in (7, 8):
                self.capture(self.a, box(before, pad))
                self.capture(self.b, box(after, pad))
                self.compare(self.a, self.a, "--max-changes", 0, rc=0)
                self.compare(self.a, self.b, "--max-changes", 0, rc=1)
                self.compare(self.b, self.a, "--allow-field", "extra.box.0", rc=1)
                self.place(box(before, pad), box(after, pad))
                groups = self.result("scan", *self.source, "--group-by", "extra.box")["groups"]
                self.assertEqual(len(groups), 2)

    def test_dynamic_boolean_is_validated_before_clipping_and_filtering(self):
        for pack, mid, prefix in (("2.8.4", 15411, "upgrade"), ("2.9.0", 3014, "VALUE")):
            source = ("--world", self.source[1], "--machine", mid, "--profile", pack)
            root = prefix + "*." + prefix
            for pad in (15, 16):
                for tail, rc in ((0, 0), (1, 0), (2, 3), ("0", 3)):
                    row = dict(id="gregtech:gt.blockmachines", x=1, y=49, z=1, mID=mid)
                    row.update({prefix + str(i): 0 for i in range(pad)})
                    row[prefix + str(pad)] = tail
                    self.region.write_bytes(build_region({0: [row]}))
                    path = self.a if tail == 0 else self.b
                    result = self.result("scan", *source, "--strict", "--out", path, rc=rc)
                    if rc:
                        self.assertEqual(result["reason"], "invalid_fields")
                    for origin in (source, ("--snapshot", path)):
                        self.result("check", *origin, "--where", root + "0=true", "--expect-count", 0, rc=rc)
                        # We can compare a valid tail's digest, but cannot read
                        # a particular value out of an omitted section.
                        expected = 3 if pad == 16 or rc else int(tail == 0)
                        self.result("check", *origin, "--where", root + str(pad) + "=false",
                                    "--expect-count", 0, rc=expected)
                    self.compare(path, path, "--max-changes", 0, rc=rc)
                    if path == self.b:
                        self.compare(self.a, self.b, "--max-changes", 0, rc=rc or 1)
                        self.compare(self.b, self.a, "--max-changes", 0, rc=rc or 1)

    def test_legacy_representation_is_never_mistaken_for_numeric_evidence(self):
        # Fixed evidence from a v1.3.5 scan of the same hidden {"z": 1.0}.
        prior = "c8975f8420fbdb00a58f39f266c6e83bf18f524e4091b2aa5691a71e8046c308"
        data = self.capture(self.a, box(1.0))
        row = data["entries"][0]
        self.assertNotEqual(row["preview_hashes"]["extra.box"], prior)
        self.assertEqual(row.pop("preview_equality")["legacy"], {"extra.box": prior})
        data["tool_version"] = data["snapshot"]["meta"]["scope"]["tool_version"] = "1.3.5"
        row["preview_hashes"]["extra.box"] = prior
        self.a.write_text(json.dumps(data), encoding="utf8")
        self.compare(self.a, self.a, "--max-changes", 0, rc=0)
        for value, rc in ((1.0, 0), (1, 1), (2.0, 1)):
            self.capture(self.b, box(value))
            for a, b in ((self.a, self.b), (self.b, self.a)):
                report = self.compare(a, b, "--max-changes", 0, rc=rc)
                self.assertEqual(report["comparison"]["preview_equality"], "legacy-representation")
                self.assertIn("Recapture", report["comparison"]["preview_note"])

    def test_partial_or_mismatched_numeric_evidence_cannot_prove_equality(self):
        data = self.capture(self.a, box(1.0))
        self.capture(self.b, box(1))
        self.compare(self.a, self.b, "--max-changes", 0, rc=0)
        for edit in (
            lambda row: row.pop("preview_equality"),
            lambda row: row["preview_equality"]["legacy"].clear(),
            lambda row: row["preview_equality"].update(mode="unknown"),
            lambda row: row["preview_hashes"].update({"extra.box": "0" * 64}),
        ):
            damaged = json.loads(json.dumps(data))
            edit(damaged["entries"][0])
            self.a.write_text(json.dumps(damaged), encoding="utf8")
            for a, b in ((self.a, self.b), (self.b, self.a), (self.a, self.a)):
                report = self.compare(a, b, "--max-changes", 0, rc=3)
                self.assertIn("preview_unverified", report["comparison"]["reasons"])
        data["entries"][0]["preview_equality"]["legacy"] = []
        self.a.write_text(json.dumps(data), encoding="utf8")
        self.error("diff", "--a", self.a, "--b", self.b, "--max-changes", 0)

    def test_metadata_and_literal_field_changes_have_independent_masks(self):
        data = self.capture(self.a, 1)
        row = data["entries"][0]
        names = ("chunk_modified", "fields.chunk_modified", "fields.fields.chunk_modified")
        for flags in ((1, 0, 0), (0, 1, 0), (0, 0, 1), (1, 1, 1)):
            for index, path in enumerate((self.a, self.b)):
                row[names[0]] = bool(index * flags[0])
                row["fields"][names[0]] = 42 + index * flags[1]
                row["fields"][names[1]] = 84 + index * flags[2]
                path.write_text(json.dumps(data), encoding="utf8")
            expected = {key for key, changed in zip(names, flags) if changed}
            for a, b in ((self.a, self.b), (self.b, self.a)):
                result = self.compare(a, b, "--max-changes", 0, rc=1)
                self.assertEqual(set(result["changes"][0]["fields"]), expected)
                for name in names:
                    rc = int(expected != {name})
                    self.compare(a, b, "--ignore", name, "--max-changes", 0, rc=rc)
                    self.compare(a, b, "--allow-field", name, rc=rc)
                self.compare(a, b, "--ignore", names[0], "--allow-field", ",".join(names[1:]), rc=0)

    def test_unknown_metadata_cannot_prove_zero_changes(self):
        data = self.capture(self.a, 1)
        row = data["entries"][0]
        row["fields"]["chunk_modified"] = 42
        row["chunk_modified"] = False
        self.a.write_text(json.dumps(data), encoding="utf8")
        for absent in (True, False):
            if absent:
                row.pop("chunk_modified")
            else:
                row["chunk_modified"] = None
            row["fields"]["chunk_modified"] = 42
            self.b.write_text(json.dumps(data), encoding="utf8")
            for a, b in ((self.a, self.b), (self.b, self.a)):
                for mask in ((), ("--ignore", "fields.chunk_modified"), ("--allow-field", "chunk_modified")):
                    result = self.compare(a, b, *mask, "--max-changes", 0, rc=3)
                    self.assertIn("unverified_chunk_modified", result["comparison"]["reasons"])
                self.compare(a, b, "--ignore", "chunk_modified", "--max-changes", 0, rc=0)
            row["fields"]["chunk_modified"] = 43
            self.b.write_text(json.dumps(data), encoding="utf8")
            self.compare(self.a, self.b, "--ignore", "chunk_modified", "--max-changes", 0, rc=1)
        row["chunk_modified"] = 0
        self.b.write_text(json.dumps(data), encoding="utf8")
        self.error("diff", "--a", self.a, "--b", self.b, "--max-changes", 0)
