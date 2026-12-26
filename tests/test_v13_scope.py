"""Scope evidence must survive filtering, caps, profile replay and persistence."""

import copy
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from gtnh_save_inspector import services
from gtnh_save_inspector.core.snapshot import Snapshot
from gtnh_save_inspector.machines import get_active_profile, profile_for_pack, set_active_profile
from tests._build import gzipped
from tests.fixtures.build_fixture import build_region as build_single_region
from tests.test_region import build_region

FIXTURE = str(Path(__file__).parent / "fixtures" / "world")


def gt(mid, x=0, **values):
    return dict(id="BaseMetaTileEntity", mID=mid, x=x, y=64, z=0, **values)


class CaptureScopeTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.addCleanup(set_active_profile, get_active_profile())
        set_active_profile(None)

    def region(self, data, dim=""):
        (self.root / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "Test"}}))
        folder = self.root / dim / "region"
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "r.0.0.mca").write_bytes(data)

    def test_scope_and_stats_without_opt_in(self):
        result = services.scan(FIXTURE)
        self.assertIsNone(result["stats"])
        scope = result["scope"]
        self.assertEqual(scope["status"], "complete")
        self.assertEqual(scope["reasons"], [])
        self.assertEqual(scope["stats"]["regions"], 1)
        self.assertEqual(scope["stats"]["chunks_parsed"], 1)
        self.assertEqual(scope["count"], len(result["entries"]))
        self.assertEqual(scope["stats"], services.scan(FIXTURE, with_stats=True)["stats"])

    def test_missing_field_is_distinct_from_no_matching_value(self):
        valid = services.scan(FIXTURE, where=["progress>99999999", "mID>0"])
        self.assertEqual(valid["entries"], [])
        self.assertEqual(valid["scope"]["status"], "complete")
        result = services.scan(FIXTURE, where=["mID<0", "mID>0", "progess>0"])
        scope = result["scope"]
        self.assertEqual(result["entries"], [])
        self.assertEqual(scope["reasons"], ["missing_fields"])
        self.assertEqual(scope["missing_fields"], ["progess"])
        self.assertEqual(scope["selection"], {
            "candidates": 3, "available": {"mID": 3, "progess": 0},
            "missing": {"mID": 0, "progess": 3},
        })

    def test_dimension_alias_and_nonexistent_dimension(self):
        result = services.scan(FIXTURE, dims=["0", "DIM_0", "overworld", "DIM99991"])
        self.assertEqual(result["dims"], ["overworld", "DIM99991"])
        self.assertEqual(result["scope"]["missing_dims"], ["DIM99991"])
        self.assertEqual(result["scope"]["reasons"], ["missing_dims"])
        self.region(build_region({0: [gt(15410)]}), "nested/dim")
        explicit = services.scan(str(self.root), dims=["nested/dim"])
        self.assertEqual(explicit["scope"]["status"], "complete")
        self.assertEqual(len(explicit["entries"]), 1)

    def test_sorted_and_unsorted_caps_both_use_tighter_limit(self):
        for sort in (None, "mID"):
            for top, limit in ((1, 2), (2, 1)):
                with self.subTest(sort=sort, top=top, limit=limit):
                    result = services.scan(FIXTURE, sort=sort, top=top, limit=limit)
                    self.assertEqual(len(result["entries"]), 1)
                    self.assertTrue(result["scope"]["truncated"])
                    self.assertEqual(result["scope"]["reasons"], ["limit_reached"])
                    self.assertEqual(result["scope"]["selection"]["candidates"], 3 if sort else 1)
        # A completed sort can prove an exact-sized page is also the full set.
        self.assertFalse(services.scan(FIXTURE, sort="mID", top=3)["scope"]["truncated"])
        self.assertFalse(services.scan(FIXTURE, limit=4)["scope"]["truncated"])

    def test_bounds_precede_filters_and_cap_and_are_inclusive(self):
        bounds = (3, 64, 3, 3, 64, 3)
        result = services.scan(FIXTURE, bounds=bounds, where="mID>0", limit=1)
        self.assertEqual([row["pos"] for row in result["entries"]], [[3, 64, 3]])
        self.assertEqual(result["scope"]["bounds"], list(bounds))
        self.assertEqual(result["scope"]["selection"]["candidates"], 1)
        self.assertEqual(len(services.scan(FIXTURE, bounds=(1, 49, 1, 2, 64, 2))["entries"]), 2)
        for invalid in ((1, 2, 3), (1, 2, 3, 0, 2, 3), (True, 2, 3, 1, 2, 3)):
            with self.assertRaises(ValueError):
                services.scan(FIXTURE, bounds=invalid)

    def test_parse_gap_without_stats_preserves_healthy_rows(self):
        for start, new_bytes in ((5, b"\0\0"), (0, b"\0\0\0\0")):
            data = bytearray(build_region({0: [gt(15410)], 1: [gt(140, 16)]}))
            offset = int.from_bytes(data[4:7], "big") * 4096 + start
            data[offset:offset + len(new_bytes)] = new_bytes
            self.region(data)
            result = services.scan(str(self.root))
            self.assertEqual(len(result["entries"]), 1)
            self.assertEqual(result["scope"]["reasons"], ["parse_errors"])
            self.assertEqual(result["scope"]["parse_errors"], 1)
            self.assertEqual(result["scope"]["stats"]["chunks"], 2)
            self.assertIsNone(result["stats"])

    def test_bounded_query_skips_unrelated_damaged_chunks_and_regions_when_profile_is_known(self):
        data = bytearray(build_region({0: [gt(15410)], 1: [gt(140, 16)]}))
        damaged = int.from_bytes(data[4:7], "big") * 4096
        data[damaged + 5:damaged + 7] = b"\0\0"
        self.region(data)
        folder = self.root / "region"
        for z in (0, -1):
            chunk = {"Level": {"xPos": -1, "zPos": z,
                               "TileEntities": (10, [dict(gt(15410, -1), z=z)])}}
            (folder / f"r.-1.{z}.mca").write_bytes(build_single_region(chunk))
        (folder / "r.1.0.mca").write_bytes(b"unreadable")
        (self.root / "level.dat").write_bytes(gzipped({
            "Data": {}, "FML": {"ModList": (10, [{"ModId": "gregtech", "ModVersion": "5.09.51.482"}])},
        }))
        for jobs in (1, 4):
            progress = []
            result = services.scan(
                str(self.root), bounds=(-1, 64, -1, 0, 64, 0), where="mID=15410",
                jobs=jobs, fast=True, with_stats=True, progress=lambda ratio, *_: progress.append(ratio),
            )
            self.assertEqual(result["profile_source"], "detected")
            # The three visited chunks are readable, but a fast spatial
            # preview cannot certify records in the unvisited regions.
            self.assertEqual(result["scope"]["status"], "partial")
            self.assertEqual(result["scope"]["reasons"], ["unverified_chunks"])
            self.assertEqual(result["stats"]["regions"], 3)
            self.assertEqual(result["stats"]["chunks"], 3)
            self.assertEqual(result["stats"]["parse_errors"], 0)
            self.assertEqual([row["pos"] for row in result["entries"]],
                             [[-1, 64, -1], [-1, 64, 0], [0, 64, 0]])
            self.assertEqual(progress, sorted(progress))
            self.assertEqual(progress[-1], 1.0)
        set_active_profile(profile_for_pack("2.9.0"))
        point = services.scan(str(self.root), bounds=(-1, 64, -1) * 2)
        self.assertEqual(point["profile_source"], "pinned")
        self.assertEqual(point["scope"]["stats"]["chunks"], 1)
        self.assertEqual(point["entries"][0]["pos"], [-1, 64, -1])

    def test_unpinned_point_keeps_version_votes_from_other_chunks(self):
        self.region(build_region({
            0: [gt(790)],
            1: [gt(15311, 16 + i, wirelessModeEnabled=1) for i in range(2)],
        }))
        result = services.scan(str(self.root), bounds=(0, 64, 0) * 2,
                               mte="MTEIndustrialCentrifuge", where="mID=790")
        self.assertEqual(result["scope"]["profile"], "2.8.4")
        self.assertEqual(result["scope"]["stats"]["chunks"], 2)
        self.assertEqual(result["scope"]["stats"]["parse_errors"], 0)
        self.assertEqual(result["scope"]["selection"]["candidates"], 1)
        self.assertEqual([row["machine"] for row in result["entries"]], ["MTEIndustrialCentrifuge"])

    def test_profile_replay_replaces_provisional_field_counts(self):
        self.region(build_region({0: [gt(790), {
            "mProgresstime": 1, "mMaxProgresstime": 2, "x": 1, "y": 64, "z": 0,
        }]}))
        first = services.scan(str(self.root))
        self.assertEqual(first["scope"]["ambiguous_ids"], [790])
        self.assertIn("ambiguous_profile", first["scope"]["reasons"])
        self.region(build_region({0: [gt(15311, i, wirelessModeEnabled=1) for i in range(2)]}), "DIM-1")
        second = services.scan(str(self.root), where="mID>0", jobs=2)
        self.assertEqual(second["scope"]["status"], "partial")
        self.assertEqual(second["scope"]["reasons"], ["missing_fields"])
        self.assertEqual(second["scope"]["missing_fields"], ["mID"])
        self.assertEqual(second["scope"]["profile"], "2.8.4")
        self.assertEqual(second["scope"]["selection"], {
            "candidates": 4, "available": {"mID": 3}, "missing": {"mID": 1},
        })
        self.assertEqual(second["entries"][0]["machine"], "MTEIndustrialCentrifuge")

    def test_projection_and_paging_leave_saved_scope_unchanged(self):
        result = services.scan(FIXTURE)
        initial = copy.deepcopy(result["scope"])
        page = services.project_scope(result["scope"], fields="mID,missing", offset=1, limit=1,
                                      entries=result["entries"][1:2])
        self.assertEqual(set(page["reasons"]), {"projection", "pagination", "missing_fields"})
        self.assertEqual(page["fields"], ["mID", "missing"])
        self.assertEqual(page["projection"]["available"], {"mID": 1, "missing": 0})
        self.assertEqual((page["count"], page["total_count"]), (1, 3))
        self.assertEqual(result["scope"], initial)
        self.assertEqual(services.project_scope(result["scope"], limit=4)["status"], "complete")
        meta = services.scan_metadata(result, {"scope": "experiment", "trial": "r1"})
        self.assertEqual(meta["user"]["scope"], "experiment")
        self.assertEqual(meta["scope"], initial)
        self.assertEqual(meta["trial"], "r1")

    def test_live_metadata_tracks_budget_and_condition_evidence(self):
        rows = services.scan(FIXTURE)["entries"]
        sample = {"machines": [{}, {}, {}], "tick": 230, "time": 999}
        meta = services.live_metadata(
            sample=sample, candidates=rows, entries=rows[:1], dims=[0], where=["mID=15410"],
            max_machines=3, pid=121, world="tmp", role="watch", until=["typo>0"],
        )
        scope = meta["scope"]
        self.assertEqual(scope["kind"], "live")
        self.assertEqual(scope["dims"], ["0"])
        self.assertEqual(scope["selection"]["candidates"], 3)
        self.assertEqual(scope["until_selection"]["missing"]["typo"], 1)
        self.assertEqual(scope["missing_fields"], ["typo"])
        self.assertEqual((scope["count"], scope["raw_count"], scope["tick"]), (1, 3, 230))
        self.assertEqual(set(scope["reasons"]), {"sample_limit", "missing_fields"})
        self.assertTrue(scope["truncated"])
        self.assertEqual(services.assess_snapshot({"snapshot": {"meta": meta}, "entries": rows[:1]})
                         ["status"], "partial")

    def test_repeated_and_missing_positions_are_flagged_during_scan(self):
        bad = gt(15410, 2)
        bad.pop("x")
        self.region(build_region({0: [gt(15410), gt(15410), gt(15410), bad]}))
        result = services.scan(str(self.root))
        self.assertEqual(len(result["entries"]), 4)
        self.assertEqual(result["scope"]["duplicates"], 1)
        self.assertEqual(result["scope"]["invalid"], 1)
        self.assertEqual(set(result["scope"]["reasons"]), {"duplicate_positions", "invalid_positions"})

    def test_malformed_file_headers_and_nonfinite_numbers_have_clear_errors(self):
        path = self.root / "invalid.json"
        for text in ("null", "42", "false", '{"snapshot":[],"entries":[]}',
                     '{"snapshot":false,"entries":[]}', '{"format":true,"entries":[]}',
                     '{"entries":[{"fields":{"n":NaN}}]}', '{"entries":[{"fields":{"n":1e500}}]}'):
            with self.subTest(text=text):
                path.write_text(text, encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "invalid.json"):
                    services.diff_files(str(path), str(path))

    def test_atomic_plain_and_gzip_keep_last_good_snapshot_after_error(self):
        for suffix in ("json", "JSON.GZ"):
            path = self.root / ("example." + suffix)
            snapshot = services.capture_snapshot(FIXTURE, sort="progress", limit=1)
            snapshot.entries[0]["fields"]["empty"] = None
            snapshot.save(path, compact=True)
            previous = path.read_bytes()
            self.assertEqual(previous.startswith(b"\x1f\x8b"), suffix.endswith(".GZ"))
            stored = services.load_snapshot(path)
            self.assertNotIn("empty", stored["entries"][0]["fields"])
            self.assertIn("empty", snapshot.entries[0]["fields"])
            self.assertEqual(snapshot.meta["scope"], stored["snapshot"]["meta"]["scope"])
            for value in (float("nan"), float("inf"), -float("inf")):
                snapshot.entries[0]["fields"]["invalid"] = value
                with self.assertRaisesRegex(ValueError, "example"):
                    snapshot.save(path)
                self.assertEqual(path.read_bytes(), previous)
                self.assertFalse(list(self.root.glob(".snapshot-*.tmp")))
            with mock.patch("gtnh_save_inspector.core.snapshot.os.replace", side_effect=OSError("locked")):
                with self.assertRaises(OSError):
                    Snapshot(source="empty").save(path)
            self.assertEqual(path.read_bytes(), previous)
            self.assertFalse(list(self.root.glob(".snapshot-*.tmp")))
