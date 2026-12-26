"""External extractor plugins.

A plugin is a Python file that defines one or more subclasses of
``gtnh_save_inspector.extractors.base.Extractor``. Loading it registers every extractor
class it defines (plus any ``EXTRACTORS = [...]`` list it exposes).

Load order: built-in extractors, then plugins in the order they were given. Registration
re-sorts by ``priority``, so a plugin can run before or after built-ins.
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import sys
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from typing import Iterable, List, Optional

from . import EXTRACTORS
from .base import Extractor


class PluginError(RuntimeError):
    """A plugin could not be loaded or failed while handling a machine."""


class PluginLog(io.StringIO):
    """Keep incidental prints out of the CLI's JSON stream, bounding chatter."""

    def write(self, text):
        super().write(text[:max(0, 512 - self.tell())])
        return len(text)


@contextmanager
def _plugin_io(log):
    if log is None:
        yield
    else:
        with redirect_stdout(log), redirect_stderr(log):
            yield


def _field_values(value):
    """Use the same object keys in memory, JSON and safe-integer paths."""
    if isinstance(value, dict):
        # The JSON encoder accepts numeric object keys but writes them as
        # strings. Non-finite keys cannot identify a field, unlike non-finite
        # readings which are later reported in invalid_fields.
        return {(key if isinstance(key, str) else json.dumps(key, allow_nan=False)):
                _field_values(child) for key, child in value.items()}
    if isinstance(value, (list, tuple)):
        return [_field_values(child) for child in value]
    return value


class _Plugin:
    """Keep plugin faults distinct from test verdicts and legacy TypeError fallback."""

    builtin = False

    def __init__(self, instance, revision, log):
        self.instance = instance
        self.name = instance.name
        self.description = instance.description
        self.priority = instance.priority
        self.revision = revision
        self.log = log
        if not isinstance(self.name, str) or not self.name.strip() or type(self.priority) is not int:
            raise PluginError("invalid extractor name or priority in %s" % type(instance).__name__)

    def _call(self, method, *args):
        try:
            with _plugin_io(self.log):
                result = getattr(self.instance, method)(*args)
            if method.startswith("matches"):
                return bool(result)
            if result is None and method == "extract_resolved":
                return None
            if not isinstance(result, dict):
                raise TypeError("expected a dictionary of fields")
            if any(not isinstance(key, str) or not key for key in result):
                raise TypeError("expected non-empty field names")
            for key in ("_preview_hashes", "_preview_invalid"):
                if key in result:
                    raise TypeError("reserved extractor field %r" % key)
            # Detect cycles, invalid values and incomparable nested keys at
            # the plugin boundary, before any output has been published.
            # Mixed numeric and string keys could collide after conversion.
            json.dumps(result, sort_keys=True, ensure_ascii=False).encode("utf-8")
            return _field_values(result)
        except (Exception, SystemExit) as exc:
            raise PluginError("%s.%s failed (%s): %s" %
                              (self.name, method, type(exc).__name__, exc)) from exc

    def matches(self, te):
        return self._call("matches", te)

    def matches_resolved(self, te, machine, profile):
        return self._call("matches_resolved", te, machine, profile)

    def extract(self, te):
        return self._call("extract", te)

    def extract_resolved(self, te, machine, profile):
        return self._call("extract_resolved", te, machine, profile)


def plugin_signature():
    """Ordered plugin provenance for snapshots. Never expose local plugin paths."""
    return ["%s:%s:%s" % (item.priority, item.name, getattr(item, "revision", type(item).__qualname__))
            for item in EXTRACTORS if not getattr(item, "builtin", False)]


def _load_module(path: str, index: int):
    module_name = "gtnh_save_inspector_plugin_%d" % index
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise PluginError("cannot load plugin: %s" % path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        # Hash and run the same source even if an old .pyc has a matching mtime.
        with open(path, "rb") as handle:
            source = handle.read()
        exec(compile(source, path, "exec"), module.__dict__)
    except (Exception, SystemExit) as exc:
        raise PluginError("plugin %s failed to import: %s" % (path, exc)) from exc
    return module, hashlib.sha256(source).hexdigest()


def _extractors_from_module(module) -> List[Extractor]:
    found: List[Extractor] = []
    declared = getattr(module, "EXTRACTORS", None)
    if declared:
        for item in declared:
            if isinstance(item, Extractor):
                found.append(item)
    for value in vars(module).values():
        if not isinstance(value, type):
            continue
        if value is Extractor or not issubclass(value, Extractor):
            continue
        if value.__module__ != module.__name__ or any(type(item) is value for item in found):
            continue
        try:
            found.append(value())
        except Exception as exc:  # pragma: no cover
            raise PluginError("cannot instantiate %s: %s" % (value.__name__, exc)) from exc
    return found


def register(extractor: Extractor) -> None:
    """Register an extractor instance and keep the registry sorted by priority."""
    EXTRACTORS.append(extractor)
    EXTRACTORS.sort(key=lambda item: item.priority)


def unregister(name: str) -> bool:
    """Remove extractors with this name (used by tests). Returns True if any were removed."""
    global EXTRACTORS
    before = len(EXTRACTORS)
    EXTRACTORS[:] = [item for item in EXTRACTORS if item.name != name]
    return len(EXTRACTORS) != before


def load_plugins(paths: Iterable[str], *, log=None) -> List[str]:
    """Load plugin files and return the names of registered extractors."""
    registered: List[str] = []
    for index, path in enumerate(paths):
        if not path:
            continue
        if not os.path.isfile(path):
            raise PluginError("plugin not found: %s" % path)
        try:
            with _plugin_io(log):
                module, revision = _load_module(os.path.abspath(path), index)
                extractors = [_Plugin(item, revision, log) for item in _extractors_from_module(module)]
        except (Exception, SystemExit) as exc:
            raise PluginError("cannot register plugin %s: %s" % (path, exc)) from exc
        if not extractors:
            raise PluginError("plugin %s did not define any Extractor subclass" % path)
        for extractor in extractors:
            register(extractor)
            registered.append(extractor.name)
    return registered


def plugin_paths_from_env() -> List[str]:
    raw = os.environ.get("GTNH_INSPECTOR_PLUGINS", "")
    separator = ";" if os.name == "nt" else ":"
    return [part for part in raw.split(separator) if part.strip()]


def load_config_plugins(cli_paths: Optional[Iterable[str]] = None, *, log=None) -> List[str]:
    """Load plugins from CLI paths plus the GTNH_INSPECTOR_PLUGINS environment variable."""
    paths: List[str] = []
    if cli_paths:
        paths.extend(cli_paths)
    env_paths = plugin_paths_from_env()
    paths.extend(env_paths)
    if not paths:
        return []
    return load_plugins(dict.fromkeys(os.path.expanduser(path) for path in paths), log=log)
