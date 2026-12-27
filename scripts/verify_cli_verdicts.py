"""Black-box acceptance gate for the CLI.

Use only the test encoders to write inputs. Derive verdicts from what we wrote,
never from another inspector command, its exit code or the previous release.
Run from a source checkout with: python scripts/verify_cli_verdicts.py
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests._build import Raw, gzipped  # noqa: E402
from tests.test_region import build_region  # noqa: E402

VERDICTS = ("PASS", "FAIL", "ERROR", "INCONCLUSIVE")
PACK = "2.8.4"
HOST = "gregtech:gt.blockmachines"


def write_world(world, **fields):
    path = world / "region" / "r.0.0.mca"
    path.parent.mkdir(parents=True, exist_ok=True)
    (world / "level.dat").write_bytes(gzipped({"Data": {"LevelName": "CLI contract"}}))
    path.write_bytes(build_region({0: [dict(id=HOST, x=1, y=49, z=1, **fields)]}))


def decode(raw):
    def unique(items):
        result = dict(items)
        if len(result) != len(items):
            raise ValueError("duplicate JSON keys")
        return result

    def nonfinite(value):
        raise ValueError("non-finite JSON number: " + value)

    return json.loads(raw.decode("utf-8"), object_pairs_hook=unique, parse_constant=nonfinite)


class Gate:
    def __init__(self, folder):
        self.folder = folder
        self.env = dict(os.environ, PYTHONPATH=str(ROOT), PYTHONNOUSERSITE="1",
                        PYTHONDONTWRITEBYTECODE="1", GTNH_INSPECTOR_PLUGINS="",
                        GTNH_INSPECTOR_CONFIG=str(folder / "none.json"),
                        GTNH_INSPECTOR_WORKSPACE=str(folder / "work"))
        self.world = folder / "sample"
        self.count = 0
        self.failures = []

    def run(self, name, expected, *args):
        self.count += 1
        report = self.folder / f"report-{self.count}.json"
        command = [sys.executable, "-B", "-m", "gtnh_save_inspector", "--no-config",
                   *map(str, args), "--json", "--report", str(report)]
        try:
            proc = subprocess.run(command, cwd=self.folder, capture_output=True, env=self.env,
                                  timeout=60)
            rc = proc.returncode
            main, other = (proc.stderr, proc.stdout) if rc == 2 else (proc.stdout, proc.stderr)
            if other or not main:
                raise ValueError(f"unexpected output streams, rc={rc}, {other[:180]!r}")
            output = decode(main)
            saved = decode(report.read_bytes())
            if rc != expected:
                raise ValueError(f"wanted {expected}, got {rc} ({saved.get('reason')})")
            if (saved.get("exit_code"), saved.get("status")) != (expected, VERDICTS[expected]):
                raise ValueError("independent report disagrees with expected verdict")
            if rc == 2:
                if output.get("code") != rc:
                    raise ValueError("structured error does not match exit code")
            elif args[0] != "scan":
                if output.get("status") != VERDICTS[expected]:
                    raise ValueError("JSON verdict does not match process")
                if not output.get("reason") or output["reason"] != saved.get("reason"):
                    raise ValueError("verdict reasons differ")
                if args[0] == "check" and output != saved:
                    raise ValueError("check report differs from the returned evidence")
                if args[0] == "check" and expected in (0, 1):
                    cause = ("expectations_met" if not expected else
                             "expectation_failed" if "--expect" in args else "count_mismatch")
                    if output["reason"] != cause:
                        raise ValueError(f"expected {cause}, got {output['reason']}")
                if args[0] == "diff" and expected in (0, 1):
                    cause = "compared" if not expected else "too_many_changes"
                    if output["reason"] != cause:
                        raise ValueError(f"expected {cause}, got {output['reason']}")
            return output
        except (OSError, ValueError, KeyError, subprocess.TimeoutExpired) as exc:
            self.failures.append(f"{name}: {exc}")
            return {}

    def capture(self, name, expected=0, pack=PACK):
        out = self.folder / (name + ".json")
        self.run(name, expected, "scan", "--world", self.world, "--profile", pack,
                 "--strict", "--all", "--out", out)
        return out

    def checks(self):
        # This table expresses intended numeric semantics, including both
        # directions of an inequality and the zero-count form of a filter.
        for field, source in (("progress", "mProgresstime"), ("outputItems", "numberOfItems"),
                              ("outputFluids", "numberOfFluids")):
            for sample, value in (("zero", 0), ("one", 1), ("text", "0")):
                valid = type(value) is int
                if field == "progress":
                    fields = {source: value}
                else:
                    container = "itemOutput" if field == "outputItems" else "fluidOutput"
                    fields = {"eyeOfHarmonyOutput" + container: {
                        "eyeOfHarmonyOutput" + source: Raw(4, value) if valid else value}}
                write_world(self.world, mID=15410, **fields)
                key = field + "-" + sample
                snapshot = self.capture(key, 0 if valid else 3)
                for origin, flags in (("raw", ("--world", self.world, "--profile", PACK)),
                                      ("snapshot", ("--snapshot", snapshot))):
                    for kind, condition, passed in (
                        ("nonzero", ("--expect-count", 1, "--expect", field + "!=0"), value != 0),
                        ("filtered", ("--where", field + "=0", "--expect-count", 0), value != 0),
                        ("zero", ("--expect-count", 1, "--expect", field + "=0"), value == 0),
                    ):
                        expected = int(not passed) if valid else 3
                        label = f"{key}/{origin}/{kind}"
                        output = self.run(label, expected, "check", *flags, "--machine", 15410, *condition)
                        if not output:
                            continue
                        if not valid:
                            if "invalid_fields" not in output["scope"]["reasons"]:
                                self.failures.append(label + ": invalid reading not identified")
                            continue
                        count = int(kind != "filtered" or value == 0)
                        if output["observations"]["count"] != count:
                            self.failures.append(label + ": wrong observed count")
                        if kind != "filtered":
                            actual = output["evidence"]["machines"][0]["values"].get(field)
                            if type(actual) is not int or actual != value:
                                self.failures.append(label + ": wrong numeric evidence")

        # A broken ID must not silently fall out of a numeric selection.
        for name, fields, expected in (("missing", {}, 3), ("other", {"mID": 13106}, 0),
                                       ("present", {"mID": 15410}, 1)):
            write_world(self.world, mProgresstime=0, **fields)
            self.run("identity/" + name, expected, "check", "--world", self.world,
                     "--profile", PACK, "--machine", 15410, "--expect-count", 0)

    def fallback(self):
        # No pinned class, or no matching row at this position. Neither
        # case licenses interpreting a boolean operand as a number.
        for kind, value, expected in (("stored", 1, 0), ("text", "1", 3), ("truncated", 0.5, 3)):
            write_world(self.world, mID=31871, mStoredEnergy=value, mProgresstime=1, mActive=1)
            path = self.capture("fallback-" + kind, expected)
            for origin, flags in (("raw", ("--world", self.world, "--all")),
                                  ("snapshot", ("--snapshot", path))):
                self.run(f"fallback/{kind}/{origin}", expected, "check", *flags, "--expect", "active=true",
                         "--where", "mStoredEnergy>0", "--expect-count", 1)
        write_world(self.world, mID=15410, mProgresstime=1)
        snapshot = self.capture("empty-region")
        for origin, flags in (("raw", ("--world", self.world, "--all")),
                              ("snapshot", ("--snapshot", snapshot))):
            for predicate, code in (("progress=false", 3), ('progress="0"', 3), ("progress>0", 0),
                                    ("active=false", 0), ("active=1", 3), ("pos>0", 3),
                                    ("chunk!=false", 3), ("fields=1", 3), ("inventory>3", 3),
                                    ("machineIds=15410", 3), ("extra!=false", 3),
                                    ("inventory.itemCount>0", 0), ("inventory.slots=false", 3)):
                self.run(f"empty/{origin}/{predicate}", code, "check", *flags, "--pos", "2,49,1",
                         "--where", predicate, "--expect-count", 0)

            for predicate, code in (('pos="1,49,1"', 3), ('fields.machineIds="15410"', 3),
                                    ("mID=15410", 1), ("mID=40", 0)):
                self.run(f"present/{origin}/{predicate}", code, "check", *flags, "--pos", "1,49,1",
                         "--where", predicate, "--expect-count", 0)

    def collections(self):
        # A fallback dictionary, a preview map, and a decoded upgrade are
        # collections. Their scalar children remain independently queryable.
        for mid, values, keys, controls in (
            (31871, {"mProgresstime": 1, "mMaxProgresstime": 3, "stored.fluid.a": 2,
                     "mFoo": "value", "mRedstoneSided": Raw(7, b"AB")},
             ("stored", "extra", "redstoneSided", "byte_paths"), ("stored.fluid.a=2", "extra.mFoo=value")),
            (15410, {"box": {str(i): i for i in range(12)}, "mOutputItem0": {"id": 15, "Count": 1}},
             ("preview_hashes", "preview_kinds", "preview_equality", "mOutputItem*.mOutputItem0"),
             ("extra.box.0=0",)),
            (15411, {"1stacksizeOfStoredUpgradeItems": 2, "1storedUpgradeItem": {"id": 1, "Count": 1}},
             ("upgrades.1", "upgrades.1.item"), ("upgrades.1.count=2",)),
        ):
            write_world(self.world, mID=mid, **values)
            snapshot = self.capture(f"collection-{mid}")
            for origin, flags in (("raw", ("--world", self.world, "--profile", PACK, "--all")),
                                  ("snapshot", ("--snapshot", snapshot))):
                for key in keys:
                    label = f"collection/{mid}/{origin}/{key}"
                    result = self.run(label, 3, "check", *flags, "--where", key + '="x"', "--expect-count", 0)
                    if result and (result.get("reason") != "missing_fields"
                                   or result["scope"].get("missing_fields") != [key]
                                   or result["observations"]["count"] != 0):
                        self.failures.append(label + ": wrong reason, affected field or count")
                for rule in controls:
                    self.run(f"child/{mid}/{origin}/{rule}", 0, "check", *flags,
                             "--where", rule, "--expect-count", 1)

    def expressions(self):
        write_world(self.world, mID=15410, mProgresstime=0, shutDownReason={"key": "stopped"})
        snapshot = self.capture("expressions")
        for origin, flags in (("raw", ("--world", self.world, "--profile", PACK)),
                              ("snapshot", ("--snapshot", snapshot))):
            target = ("check", *flags, "--machine", 15410)
            for name, expected, condition in (
                ("wrong-domain", 2, ("--expect", "progress!=false")),
                ("quoted-and", 2, ("--where", 'shutdown="stopped" AND machine="MTEEyeOfHarmony"',
                                    "--expect-count", 0)),
                ("separate-clauses", 1, ("--where", 'shutdown="stopped"', "--where",
                                        'machine="MTEEyeOfHarmony"', "--expect-count", 0)),
                ("genuine-zero", 0, ("--where", "progress>0", "--expect-count", 0)),
            ):
                self.run(f"expressions/{origin}/{name}", expected, *target, *condition)

    def indexed(self):
        # A dynamic key can be nested, flattened, grouped or renamed by a
        # decoder. The original NBT kind determines the expected answer.
        for pack, mid, nbt, path, valid, invalid in (
            (PACK, 10503, "eDATA.qX0", "eDATA.qX0", 1, 0.5),
            (PACK, 15415, "inputPlasmas.0fluidAmount", "inputPlasmas.0fluidAmount", 1, "1"),
            (PACK, 15411, "8stacksizeOfStoredUpgradeItems", "upgrades.8.count", 1, 0.5),
            ("2.9.0", 12791, "fuelsamount8", "fuelsamount*.fuelsamount8", 0.5, "0.5"),
            ("2.9.0", 15757, "nanite8", "nanites.nanite8", 1, "1"),
        ):
            for suffix, value, expected in (("valid", valid, 0), ("invalid", invalid, 3)):
                parent, _, key = nbt.partition(".")
                write_world(self.world, mID=mid, **{parent: {key: value} if key else value})
                label = f"series-{mid}-{suffix}"
                snapshot = self.capture(label, expected, pack)
                for origin, flags in (("raw", ("--world", self.world, "--profile", pack, "--all")),
                                      ("snapshot", ("--snapshot", snapshot))):
                    self.run(f"{label}/{origin}", expected, "check", *flags, "--expect-count", 1,
                             "--expect", path + "=" + json.dumps(value))
        for name, raw, expected in (("true", 1, 0), ("false", 0, 1), ("invalid", 2, 3)):
            write_world(self.world, mID=15411, upgrades={"upgrade1": 1}, upgrade0=raw)
            key = "flag-" + name
            snapshot = self.capture(key, 3 if expected == 3 else 0)
            for origin, flags in (("raw", ("--world", self.world, "--profile", PACK)),
                                  ("snapshot", ("--snapshot", snapshot))):
                self.run(f"{key}/{origin}", expected, "check", *flags, "--expect", "upgrade*.upgrade0=true")

    def previews(self):
        for width in (7, 8):
            data = {str(i): 0 for i in range(width)}
            paths = []
            for name, number in (("integer", 1), ("floating", 1.0), ("other", 2)):
                write_world(self.world, mID=15410, box=dict(data, z=number))
                paths.append(self.capture(f"preview-{width}-{name}"))
            for a, b, expected in ((0, 0, 0), (0, 1, 0), (1, 0, 0), (0, 2, 1), (2, 0, 1)):
                name = f"diff/{width}/{a}-{b}"
                diff = self.run(name, expected, "diff", "--a", paths[a], "--b", paths[b],
                                "--strict", "--max-changes", 0)
                if diff and diff.get("total_changes") != expected:
                    self.failures.append(name + ": wrong change count")


def main():
    with tempfile.TemporaryDirectory(prefix="gsi-contract-") as tmp:
        gate = Gate(Path(tmp).resolve())
        gate.checks()
        gate.expressions()
        gate.indexed()
        gate.fallback()
        gate.collections()
        gate.previews()
        for failure in gate.failures:
            print(failure, file=sys.stderr)
        print(f"CLI contract: {gate.count} commands, {len(gate.failures)} unexpected results")
        return int(bool(gate.failures))


if __name__ == "__main__":
    raise SystemExit(main())
