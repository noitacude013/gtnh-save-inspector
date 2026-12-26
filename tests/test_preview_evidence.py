"""Bounded previews must preserve evidence through capture, reload and diff."""

import json

from tests._build import gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


def tank(x):
    return {**{str(i): i for i in range(10)}, "x": x}


class PreviewEvidenceTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.world = self.root / "world"
        self.region = self.world / "region" / "r.0.0.mca"
        self.region.parent.mkdir(parents=True)
        (self.world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Preview"}}))

    def capture(self, name, data, rc=0):
        self.region.write_bytes(build_region({0: [dict(TILE_ENTITIES[0], **data)]}))
        return self.result("scan", "--world", self.world, "--strict", "--compact",
                           "--safe-integers", "--out", self.root / name, rc=rc)["entries"][0]

    def compare(self, *args, rc=0):
        return self.result("diff", "--a", self.root / "a.json", "--b", self.root / "b.json",
                           *args, rc=rc)

    def test_array_ancestor_masks_only_the_named_branch(self):
        for i, name in enumerate(("a.json", "b.json")):
            self.capture(name, {"tanks": (10, [{"fluids": tank(i)}])})
        for path in ("extra.tanks", "extra.tanks[0]", "extra.tanks[0].fluids"):
            self.compare("--ignore", path, "--max-changes", 0)
            self.compare("--allow-field", path)
        for path in ("extra.tank", "extra.tanks[1]", "extra.tanks[0].fluid"):
            self.compare("--ignore", path, "--max-changes", 0, rc=1)
            self.compare("--allow-field", path, rc=1)

    def test_literal_and_nested_keys_do_not_share_evidence_or_masks(self):
        def capture(name, literal, nested):
            row = self.capture(name, {"box.sub": tank(literal), "box": {"sub": tank(nested)},
                                      "box%2Esub": tank(4), "box[0]": tank(5)})
            self.assertEqual(set(row["preview_hashes"]), {
                "extra.box.sub", "extra.box%2Esub", "extra.box%252Esub", "extra.box%5B0%5D",
            })
        capture("a.json", 1, 1)
        capture("b.json", 2, 1)
        self.compare("--max-changes", 0, rc=1)
        self.compare("--ignore", "extra.box", "--max-changes", 0, rc=1)
        self.compare("--allow-field", "extra.box.sub")
        capture("b.json", 1, 2)
        self.compare("--ignore", "extra.box.sub", "--max-changes", 0, rc=1)
        self.compare("--allow-field", "extra.box.sub", rc=1)
        self.compare("--allow-field", "extra.box")

    def test_real_marker_and_stable_compounds(self):
        for i, name in enumerate(("a.json", "b.json")):
            row = self.capture(name, {"box": {"...": i, **tank(1)}})
            self.assertEqual(row["fields"]["extra"]["box"]["..."], i)
        self.compare("--max-changes", 0, rc=1)
        for i, name in enumerate(("a.json", "b.json")):
            order = range(40) if not i else reversed(range(40))
            self.capture(name, {f"key{k}": dict(reversed(list(tank(1).items()))) if i else tank(1)
                                for k in order})
        self.compare("--max-changes", 0)

    def test_v13_dotted_previews_recover_unique_paths_but_flag_collisions(self):
        for ambiguous in (False, True):
            data = {"box.sub": tank(1)}
            if ambiguous:
                data["box"] = {"sub": tank(2)}
            self.capture("b.json", data)
            old = json.loads((self.root / "b.json").read_bytes())
            old["tool_version"] = "1.3"
            hashes = old["entries"][0]["preview_hashes"]
            hashes["extra.box.sub"] = hashes.pop("extra.box%2Esub")
            (self.root / "a.json").write_text(json.dumps(old), encoding="utf8")
            result = self.compare("--strict", rc=3 if ambiguous else 0)
            self.assertEqual(result["changes"], [])
            if ambiguous:
                self.assertIn("preview_unverified", result["comparison"]["reasons"])

    def test_nonfinite_in_omitted_tail_is_invalid_after_reload(self):
        for invalid in (float("nan"), float("inf"), float("-inf")):
            for index in (7, 8):
                values = [1.] * 9
                values[index] = invalid
                row = self.capture("a.json", {"levels": (6, values)}, rc=3)
                self.assertTrue(row["invalid_fields"])
                result = self.result("check", "--snapshot", self.root / "a.json",
                                     "--expect-count", "1", rc=3)
                self.assertEqual(result["reason"], "invalid_fields")
