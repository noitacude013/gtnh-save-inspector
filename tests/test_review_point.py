"""Offline single-position strict mode must react to missing version evidence."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from gtnh_save_inspector import services
from gtnh_save_inspector.cli import main as cli
from gtnh_save_inspector.machines import (get_active_profile, global_profile,
                                         set_active_profile, set_global_profile)
from tests._build import gzipped
from tests.fixtures.build_fixture import TILE_ENTITIES
from tests.test_region import build_region


class PointEvidenceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(set_active_profile, get_active_profile())
        self.addCleanup(set_global_profile, global_profile())
        (self.root / "region").mkdir()
        (self.root / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Test"}}))

    def region(self, entities):
        (self.root / "region" / "r.0.0.mca").write_bytes(build_region(entities))

    def invoke(self, *params, rc=0, cmd="show"):
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = cli.main(["--no-config", cmd, "--world", str(self.root), "--pos", "1,49,1", "--json",
                             *params])
        self.assertEqual(code, rc, err.getvalue() or out.getvalue())
        return json.loads((err if code else out).getvalue())

    def test_ambiguous_profile_is_uncertain_even_at_unique_position(self):
        for mid in (790, 148, 12734):
            with self.subTest(mid=mid):
                self.region({0: [dict(id="BaseMetaTileEntity", mID=mid, x=1, y=49, z=1)]})
                self.assertEqual(self.invoke("--strict", rc=3)["reason"], "ambiguous_profile")
                detail = self.invoke("--fields", "mID")
                self.assertEqual(detail["ambiguous_ids"], [mid])
                self.assertEqual(detail["reason"], "ambiguous_profile")
                self.assertEqual(self.invoke("--strict", cmd="dump")["nbt"]["mID"], mid)
                self.assertNotEqual(self.invoke("--profile", "2.8.4", "--strict")["machine"],
                                    self.invoke("--profile", "2.9.0", "--strict")["machine"])

    def test_other_chunks_can_resolve_point_version(self):
        self.region({0: [dict(id="BaseMetaTileEntity", mID=790, x=1, y=49, z=1)],
                     1: [dict(id="BaseMetaTileEntity", mID=15311, x=x, y=49, z=1,
                              wirelessModeEnabled=1) for x in (16, 17)]})
        self.assertEqual(self.invoke("--strict")["machine"], "MTEIndustrialCentrifuge")

    def test_malformed_value_cannot_satisfy_strict_output(self):
        self.region({0: [dict(TILE_ENTITIES[0], eyeOfHarmonyOutputpityChance=float("nan"))]})
        self.assertEqual(self.invoke("--strict", "--fields", "pityChance", rc=3)["reason"], "invalid_fields")
        self.assertIn("pityChance", self.invoke()["invalid_fields"])
        self.assertIsNone(self.invoke()["fields"]["pityChance"])
        self.assertEqual(self.invoke("--strict", "--fields", "progress")["fields"]["progress"], 29178)

    def test_strict_show_decodes_the_checked_tile_without_reopening_the_save(self):
        self.region({0: [TILE_ENTITIES[0]]})
        with patch.object(services, "open_world", side_effect=AssertionError("world reopened")):
            detail = self.invoke("--strict", "--profile", "2.8.4")
            self.assertEqual(detail["fields"]["mID"], 15410)
