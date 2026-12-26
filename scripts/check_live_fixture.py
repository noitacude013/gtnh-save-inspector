"""Exercise the existing agent on a disposable JVM and a matching anonymous save.

Run from a source checkout with java and javac (JDK 11+) on PATH.
No Minecraft install, real game PID or user save is needed.
"""

from __future__ import annotations

import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from gtnh_save_inspector.live.attach import default_artifact_paths
from gtnh_save_inspector.machines import profile_for_pack
from scripts import e2e_check
from tests.fixtures.build_fixture import TAG_COMPOUND, TILE_ENTITIES, build_region

FIXTURES = ROOT / "tests" / "fixtures"
HIDDEN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def world_fixture(folder):
    world = folder / "fixture"
    region = world / "PERSONAL_DIM_180" / "region"
    region.mkdir(parents=True)
    shutil.copyfile(FIXTURES / "world" / "level.dat", world / "level.dat")
    eye = dict(next(te for te in TILE_ENTITIES if te.get("mID") == 15410), x=104, y=49, z=104)
    chunk = {"Level": {"xPos": 6, "zPos": 6, "TileEntities": (TAG_COMPOUND, [eye])}}
    (region / "r.0.0.mca").write_bytes(build_region(chunk))
    return str(world)


def compile_fixture(javac, folder):
    # The test doubles only need matching names and a handful of fields.
    sources = list((FIXTURES / "live").glob("*.java"))
    profile = profile_for_pack("2.8.4")
    for mid in (91, 790, 9403, 15311, 15331, 15410):
        machine = profile.machine_for_id(mid)
        package, name = machine.class_name.rsplit(".", 1)
        parent = " extends net.minecraft.server.MinecraftServer.MTEMultiBlockBase" if mid != 91 else ""
        source = folder / (name + ".java")
        source.write_text("package %s;\npublic class %s%s {}\n" % (package, name, parent), encoding="utf-8")
        sources.append(source)
    subprocess.run([javac, "--release", "11", "-encoding", "UTF-8", "-d", str(folder), *map(str, sources)],
                   check=True, cwd=folder, timeout=45, creationflags=HIDDEN)


def exercise(java, folder, world):
    command = [java, "-cp", str(folder), "net.minecraft.server.MinecraftServer",
               "--version", "GTNH-Inspector-Fixture"]
    with subprocess.Popen(command, cwd=folder, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, creationflags=HIDDEN) as target:
        try:
            deadline = time.monotonic() + 15
            while not (folder / "ready").is_file():
                if target.poll() is not None or time.monotonic() >= deadline:
                    raise RuntimeError("fixture JVM did not start")
                time.sleep(0.05)
            print("Testing the local fixture JVM (PID %d)" % target.pid, flush=True)
            e2e_check.live_checks(target.pid, world)
            output, _ = target.communicate("threads\n", timeout=10)
            threads = output.strip().splitlines()[-1:] == ["0"]
            e2e_check.RESULTS.append(("all fixture samplers stopped", threads and target.returncode == 0,
                                      target.returncode, output.strip()))
        finally:
            if target.poll() is None:
                target.kill()
                target.wait(timeout=5)


def main():
    java, javac = shutil.which("java"), shutil.which("javac")
    if not java or not javac:
        raise SystemExit("JDK 11+ required. Put both java and javac on PATH.")
    with tempfile.TemporaryDirectory(prefix="gtnh-live-test-") as directory:
        folder = Path(directory).resolve()
        settings = dict(TMP=directory, TEMP=directory, TMPDIR=directory,
                        GTNH_INSPECTOR_CONFIG=str(folder / "config.json"), GTNH_INSPECTOR_PLUGINS="",
                        GTNH_PROBE_AGENT_JAR="", GTNH_PROBE_ATTACH_DIR="", GTNH_PROBE_JAVA=java, E2E_JAVA=java)
        with patch.dict(os.environ, settings), patch.object(e2e_check, "TMP", directory), \
                patch.object(e2e_check, "RESULTS", []):
            jar, attach = default_artifact_paths()
            if not jar.is_file() or not (attach / "AttachMain.class").is_file():
                raise SystemExit("The prebuilt probe and attach helper are required.")
            compile_fixture(javac, folder)
            exercise(java, folder, world_fixture(folder))
            return e2e_check.summarize(e2e_check.RESULTS)


if __name__ == "__main__":
    sys.exit(main())
