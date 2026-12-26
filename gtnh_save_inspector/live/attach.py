"""Locating Java and attaching the live probe agent to a running JVM."""

from __future__ import annotations

import base64
from contextlib import contextmanager
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import List, Optional, Tuple

AGENT_JAR_NAME = "live-probe-20.jar"
AGENT_CLASS = "LiveProbeAgent20"


class AttachError(RuntimeError):
    """Raised when the live probe cannot be attached."""


def probe_integer(value, name, *, minimum=-(1 << 31), maximum=(1 << 31) - 1):
    """Validate numeric arguments before an attach replaces another sampler."""
    try:
        if isinstance(value, bool) or (isinstance(value, float) and not value.is_integer()):
            raise ValueError
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("%s must be an integer" % name) from None
    if number < minimum:
        raise ValueError("%s must be at least %d" % (name, minimum))
    if maximum is not None and number > maximum:
        raise ValueError("%s must be at most %d" % (name, maximum))
    return number


def _agents_root() -> Path:
    """Repository-level ``agents/`` directory (source checkout only)."""
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "agents" / "java" / "LiveProbeAgent20.java"
        if candidate.is_file():
            return parent / "agents"
    return here.parent / "agent"


def _package_agent_dir() -> Path:
    return Path(__file__).resolve().parent / "agent"


def default_artifact_paths() -> Tuple[Path, Path]:
    """Return (agent jar, attach class directory), preferring packaged artifacts."""
    jar_override = os.environ.get("GTNH_PROBE_AGENT_JAR")
    attach_override = os.environ.get("GTNH_PROBE_ATTACH_DIR")
    if jar_override and os.path.isfile(jar_override):
        attach_dir = Path(attach_override) if attach_override else _package_agent_dir() / "attach"
        if (attach_dir / "AttachMain.class").is_file():
            return Path(jar_override), attach_dir
    package = _package_agent_dir()
    jar = package / AGENT_JAR_NAME
    if jar.is_file():
        attach_dir = package / "attach"
        if (attach_dir / "AttachMain.class").is_file():
            return jar, attach_dir
    root = _agents_root()
    return root / AGENT_JAR_NAME, root / "attach"


def find_java(explicit: Optional[str] = None) -> str:
    """Locate a JDK 11+ ``java`` executable (attach needs ``jdk.attach``)."""
    candidates: List[str] = []
    if explicit:
        candidates.append(explicit)
    env_java = os.environ.get("GTNH_PROBE_JAVA")
    if env_java:
        candidates.append(env_java)
    java_home = os.environ.get("JAVA_HOME")
    if java_home:
        candidates.append(os.path.join(java_home, "bin", "java"))
    on_path = shutil.which("java")
    if on_path:
        candidates.append(on_path)
    for candidate in candidates:
        if candidate and os.path.isfile(candidate):
            return candidate
    raise AttachError(
        "no Java executable found; pass --java <path-to-jdk-bin/java> or set JAVA_HOME"
    )


def java_version(java: str) -> Tuple[int, str]:
    try:
        result = subprocess.run(
            [java, "-version"], capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
    except OSError as exc:
        raise AttachError("cannot run %s: %s" % (java, exc)) from exc
    output = (result.stderr or "") + (result.stdout or "")
    match = re.search(r'version "(\d+)', output)
    if not match:
        return 0, output.strip()
    major = int(match.group(1))
    if major == 1:
        match2 = re.search(r'version "1\.(\d+)', output)
        major = int(match2.group(1)) if match2 else 0
    return major, output.strip()


def _build(path: Path) -> None:
    """Best-effort compile fallback for source checkouts (requires javac + jar)."""
    javac = shutil.which("javac")
    jar_tool = shutil.which("jar")
    root = _agents_root()
    if not javac or not jar_tool:
        raise AttachError(
            "live-probe.jar is missing and javac/jar are not available; "
            "build it with agents/build.ps1 or agents/build.sh"
        )
    cache = Path(tempfile.gettempdir()) / "gtnh-save-inspector-build-20"
    cache.mkdir(parents=True, exist_ok=True)
    sources = [str(root / "java" / "LiveProbeAgent20.java"), str(root / "java" / "AttachMain.java")]
    subprocess.run([javac, "--release", "8", "-d", str(cache / "agent")] + [sources[0]], check=True)
    subprocess.run([javac, "--release", "11", "-d", str(cache / "attach")] + [sources[1]], check=True)
    manifest = cache / "manifest.txt"
    manifest.write_text(
        "Agent-Class: LiveProbeAgent20\nCan-Redefine-Classes: false\nCan-Retransform-Classes: false\n",
        encoding="ascii",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [jar_tool, "cfm", str(path), str(manifest), "-C", str(cache / "agent"), "."], check=True
    )
    attach_dir = path.parent / "attach"
    attach_dir.mkdir(parents=True, exist_ok=True)
    built_class = cache / "attach" / "AttachMain.class"
    if built_class.is_file():
        shutil.copy2(built_class, attach_dir / "AttachMain.class")


def ensure_artifacts() -> Tuple[Path, Path]:
    """Return usable (agent jar, attach dir), building them if needed."""
    jar, attach_dir = default_artifact_paths()
    if not jar.is_file() or not (attach_dir / "AttachMain.class").is_file():
        try:
            _build(jar)
        except AttachError:
            raise
        except Exception as exc:  # pragma: no cover - environment specific
            raise AttachError("failed to build the live probe agent: %s" % exc) from exc
    if not jar.is_file() or not (attach_dir / "AttachMain.class").is_file():
        raise AttachError("live probe artifacts are missing; run agents/build.ps1")
    # Old probes emit untyped decimal strings with no version on individual
    # frames. Check the entry point before loading an override into a JVM.
    try:
        with zipfile.ZipFile(jar) as archive:
            manifest = archive.read("META-INF/MANIFEST.MF").decode("utf-8")
            agents = re.findall(r"(?im)^Agent-Class:[ \t]*([^\r\n]*)", manifest)
            compatible = agents == [AGENT_CLASS] and AGENT_CLASS + ".class" in archive.namelist()
    except (OSError, KeyError, UnicodeError, zipfile.BadZipFile, RuntimeError) as exc:
        raise AttachError("unreadable live probe agent %s: %s" % (jar, exc)) from exc
    if not compatible:
        raise AttachError("incompatible live probe agent %s: expected %s (protocol 21). "
                          "Check GTNH_PROBE_AGENT_JAR" % (jar, AGENT_CLASS))
    return jar, attach_dir


def stop_flag_path(pid: int) -> Path:
    return Path(tempfile.gettempdir()) / "gtnh-save-inspector" / ("probe-%d.stop" % pid)


def java_candidates(explicit: Optional[str] = None) -> List[str]:
    """Every usable JDK 11+ candidate, in preference order.

    GTNH 2.9.0 runs on Java 25 while the full EXE embeds an older runtime; the
    attach helper is mostly version independent, but a failure with one java
    must not stop us from trying the one the launcher actually uses.
    """
    ordered: List[str] = []
    for candidate in (
        explicit,
        os.environ.get("GTNH_PROBE_JAVA"),
        os.path.join(os.environ["JAVA_HOME"], "bin", "java") if os.environ.get("JAVA_HOME") else None,
        shutil.which("java"),
    ):
        if candidate and os.path.isfile(candidate) and candidate not in ordered:
            ordered.append(candidate)
    usable = []
    for candidate in ordered:
        try:
            major, _version = java_version(candidate)
        except AttachError:
            continue
        if major >= 11:
            usable.append(candidate)
    return usable


def _encoded_path(value):
    return base64.b64encode(str(value).encode("utf-8")).decode("ascii")


def probe_paths(output, stop):
    """Keep path delimiters out of the agent's semicolon-separated options."""
    def option(key, path):
        value = str(path)
        if ";" in value or value != value.strip():
            return key + "64=" + _encoded_path(value)
        return key + "=" + value

    return option("out", output) + ";" + option("stop", stop)


def _remove_options_file(path):
    """A Windows reader can briefly keep the file locked after agentmain returns."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        # Never hide an attach result: the JVM may be sampling already. Keep
        # retries bounded and let even a short-lived CLI finish its cleanup.
        def retry():
            for delay in (0.05, 0.15, 0.3, 0.5, 1.0):
                time.sleep(delay)
                try:
                    path.unlink(missing_ok=True)
                    return
                except OSError:
                    continue

        threading.Thread(target=retry, name="probe-options-cleanup", daemon=False).start()


@contextmanager
def _attach_options(jar, options):
    # Windows HotSpot can silently truncate jar=options at 1023 bytes.
    # Keep headroom and use a short ASCII reference for non-ASCII options
    # too. loadAgent waits for agentmain to read the file synchronously.
    raw = options.encode("utf-8")
    if options.isascii() and len(str(jar).encode("utf-8")) + len(raw) < 768:
        yield options
        return
    path = None
    try:
        try:
            with tempfile.NamedTemporaryFile(prefix="gtnh-probe-", suffix=".args",
                                             delete=False) as stream:
                path = Path(stream.name)
                stream.write(raw)
        except OSError as exc:
            raise AttachError("cannot write probe options: %s" % exc) from exc
        yield "file64=" + _encoded_path(path)
    finally:
        if path is not None:
            _remove_options_file(path)


def attach_agent(
    pid: int,
    agent_args: str,
    java: Optional[str] = None,
) -> str:
    """Attach the live probe agent; returns the attacher process output.

    Tries the configured java first and falls back to the other installed
    JDKs when the attach handshake fails (a mismatched runtime, a locked
    tooling directory, ...).
    """
    if pid <= 0:
        raise AttachError("invalid pid: %r" % pid)
    candidates = java_candidates(java)
    if not candidates:
        raise AttachError(
            "no JDK 11+ java found; pass --java <path-to-jdk-bin/java> or set JAVA_HOME"
        )
    jar, attach_dir = ensure_artifacts()
    with _attach_options(jar, agent_args) as options:
        return _load_agent(pid, jar, attach_dir, options, candidates)


def _load_agent(pid, jar, attach_dir, agent_args, candidates):
    errors = []
    for java_path in candidates:
        command = [
            java_path,
            "--add-modules",
            "jdk.attach",
            "-cp",
            str(attach_dir),
            "AttachMain",
            str(pid),
            str(jar),
            agent_args,
        ]
        try:
            result = subprocess.run(
                command, capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=60,
            )
        except subprocess.TimeoutExpired:
            errors.append("%s: attach timed out" % java_path)
            continue
        except OSError as exc:
            errors.append("%s: %s" % (java_path, exc))
            continue
        if result.returncode == 0:
            return (result.stdout or "").strip()
        message = (result.stderr or result.stdout or "").strip()
        errors.append("%s: attach failed (exit %d): %s" % (java_path, result.returncode, message))
    raise AttachError("; ".join(errors))


def clear_stop_flag(pid: int) -> None:
    path = stop_flag_path(pid)
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def request_stop(pid: int) -> Path:
    path = stop_flag_path(pid)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("stop\n", encoding="ascii")
    return path


def session_stop_path(pid):
    import uuid
    shared = stop_flag_path(pid)
    shared.parent.mkdir(parents=True, exist_ok=True)
    return shared.with_name(shared.name + "." + uuid.uuid4().hex)


def stop_acknowledged(path, output, *, offset=0, search_all=False) -> bool:
    """Poll an existing request without recreating a flag the JVM has removed."""
    path = Path(path)
    if not path.exists():
        return True
    try:
        with open(output, "rb") as handle:
            # A new writer can append a sample after our terminal record.
            # Only search the full session once, at the timeout boundary.
            size = os.fstat(handle.fileno()).st_size
            handle.seek(offset if search_all else max(offset, size - 4096))
            while handle.tell() < size:
                line = handle.readline()
                if not line:
                    break
                if b'"status"' not in line or len(line) > 4096:
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    continue
                if (isinstance(record, dict)
                        and record.get("_session") == path.name
                        and record.get("status") in ("done", "stopped")):
                    path.unlink(missing_ok=True)
                    return True
    except OSError:
        pass
    return False


def stop_session(path, output, timeout=2.0, *, offset=0):
    """Keep the request until the JVM acknowledges termination."""
    path = Path(path)
    # The agent acknowledges by deleting the file. On Windows that can fail
    # if it sees the request while Python still holds the write handle.
    staged = path.with_name(path.name + ".tmp")
    try:
        staged.write_text("stop\n", encoding="ascii")
        staged.replace(path)
    except OSError:
        try:
            staged.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    deadline = time.monotonic() + timeout
    while True:
        expired = time.monotonic() >= deadline
        if stop_acknowledged(path, output, offset=offset, search_all=expired):
            return True
        if expired:
            return False
        time.sleep(0.05)
