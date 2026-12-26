"""Diff masks must never turn one field selector into two permissions."""

import json

from tests._build import gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region
from tests.test_v13_cli import CommandTest


class DiffMaskTest(CommandTest):
    def setUp(self):
        super().setUp()
        self.a = self.root / "a.json"
        self.b = self.root / "b.json"
        self.args = ("diff", "--a", self.a, "--b", self.b)

    def scan_tile(self, path, tile, *flags):
        world = self.root / "world"
        region = world / "region" / "r.0.0.mca"
        region.parent.mkdir(parents=True, exist_ok=True)
        (world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Mask"}}))
        region.write_bytes(build_region({0: [tile]}))
        self.result(*flags, "scan", "--world", world, "--machine", 15410,
                    "--out", path, "--strict")

    def capture(self, before, after):
        baseline = self.scan("--machine", 15410)
        for path, payload in ((self.a, before), (self.b, after)):
            data = json.loads(json.dumps(baseline))
            data["entries"][0]["fields"].update(payload)
            path.write_text(json.dumps(data), encoding="utf8")
        self.result(*self.args, "--max-changes", 0, rc=1)

    def masks(self, path, *, rc):
        self.result(*self.args, "--ignore", path, "--max-changes", 0, rc=rc)
        self.result(*self.args, "--allow-field", path, rc=rc)

    def test_unchanged_literal_shadows_a_changed_nested_field_on_real_plugin_output(self):
        plugin = self.root / "meter.py"
        plugin.write_text("""from gtnh_save_inspector.extractors.base import Extractor
class Meter(Extractor):
    priority = 1
    name = "Meter"
    def matches(self, te): return te.get("mID") == 15410
    def extract(self, te): return {"foo.bar": 1, "foo": {"bar": te["mProgresstime"]}}
""", encoding="utf8")
        for value, source in enumerate((self.a, self.b), 10):
            self.scan_tile(source, dict(TILE_ENTITIES[0], mProgresstime=value), "--plugin", plugin)
            self.result("check", "--snapshot", source, "--expect", "foo.bar=1")
        self.masks("foo.bar", rc=1)
        self.masks("fields.foo.bar", rc=1)
        self.masks("foo", rc=0)

    def test_unchanged_nested_field_does_not_shadow_a_literal(self):
        self.capture({"foo.bar": 1, "foo": {"bar": 2}},
                     {"foo.bar": 3, "foo": {"bar": 2}})
        self.masks("fields.foo.bar", rc=0)
        self.masks("foo", rc=1)

    def test_a_mask_cannot_change_its_meaning_after_filtering(self):
        def payload(n, prefix):
            data = {"foo.bar": n, "foo": {"bar": n}}
            return {"outer": data} if prefix else data

        for prefix in ("", "outer."):
            self.capture(payload(1, prefix), payload(2, prefix))
            name = prefix + "foo.bar"
            self.masks(name, rc=1)
            self.result(*self.args, "--ignore", name, "--allow-field", "fields." + name, rc=1)
            self.result(*self.args, "--ignore", name, "--allow-field", prefix + "foo")

    def test_literal_root_and_nested_subtree_keep_separate_permissions(self):
        def payload(outer, inner):
            return {"foo.bar": {"k": outer}, "foo": {"bar": {"k": inner}}}
        self.capture(payload(1, 1), payload(2, 1))
        self.masks("foo.bar.k", rc=1)
        self.masks("foo.bar", rc=0)
        self.capture(payload(1, 1), payload(1, 2))
        self.masks("foo.bar.k", rc=0)
        self.masks("foo.bar", rc=1)
        self.capture({"foo.bar": {"k": 1}, "foo.bar.k": 7},
                     {"foo.bar": {"k": 2}, "foo.bar.k": 7})
        self.masks("foo.bar.k", rc=1)

    def test_a_literal_that_disappears_cannot_authorize_an_unrelated_new_path(self):
        self.capture({"outer": {"foo.bar": 1, "foo": {}}},
                     {"outer": {"foo": {"bar": 2}}})
        self.masks("outer.foo.bar", rc=1)
        self.masks("outer", rc=0)

    def test_explicit_qualification_and_literal_fields_prefix(self):
        self.capture({"fields.foo": 1, "foo": 2}, {"fields.foo": 3, "foo": 2})
        self.masks("fields.foo", rc=1)
        self.masks("fields.fields.foo", rc=0)
        self.capture({"fields.foo": 1, "foo": 2}, {"fields.foo": 1, "foo": 3})
        self.masks("fields.foo", rc=0)
        self.masks("fields.fields.foo", rc=1)

    def test_hidden_preview_and_real_omitted_key_do_not_share_a_mask(self):
        for value, path in enumerate((self.a, self.b)):
            tank = {str(i): i for i in range(10)}
            tank["x"] = value
            tile = dict(TILE_ENTITIES[0], foo=tank, **{"foo.__omitted__": 1})
            self.scan_tile(path, tile)
        self.masks("extra.foo.__omitted__", rc=1)
        self.masks("extra.foo", rc=0)
        result = self.result(*self.args, "--max-changes", 0, rc=1)
        fields = result["changes"][0]["fields"]
        self.assertNotIn("extra.foo.__omitted__", fields)
        self.assertEqual(list(fields.values())[0]["preview_path"], "extra.foo")

    def test_qualified_mirror_is_still_a_single_permission(self):
        for key, path in (("broken", self.a), ("fixed", self.b)):
            self.scan_tile(path, dict(TILE_ENTITIES[0], shutDownReason={"key": key, "other": 3}))
        self.masks("fields.shutDownReason.key,fields.shutdown", rc=0)
        self.masks("fields.shutDownReason,fields.shutdown", rc=0)
        self.masks("fields.shutDownReason.other,fields.shutdown", rc=1)
