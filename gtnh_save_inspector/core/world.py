"""World save sources: a directory, or a backup .zip, with dimension/region discovery."""

from __future__ import annotations

import os
import re
import threading
import zipfile
from collections import Counter
from functools import cached_property
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple, Union

from . import nbt
from .region import RegionFile, level_of, tile_entities_of

REGION_DIR_RE = re.compile(r"(?:(?P<dir>.+)/)?region/", re.IGNORECASE | re.ASCII)
REGION_FILE_RE = re.compile(r"r\.(-?\d+)\.(-?\d+)\.mca", re.IGNORECASE | re.ASCII)
ChunkNeedle = Union[bytes, Tuple[bytes, ...]]
# Escape physical children named like a root selector. A literal "." path
# component is forbidden in both directory and archive discovery.
_CHILD_LABELS = {"overworld": "./overworld", "0": "./0"}
_CHILD_FOLDERS = {label: folder for folder, label in _CHILD_LABELS.items()}


def _dimension_label(folder):
    if not folder:
        return "overworld"
    return _CHILD_LABELS.get(folder, folder)


def _dimension_folder(label):
    if label == "overworld":
        return ""
    return _CHILD_FOLDERS.get(label, label)


def _spelling(name, choices):
    """Exact spelling wins. Never choose between two case variants by order."""
    folded = name.casefold()
    matches = [value for value in choices if value.casefold() == folded]
    if name in matches or not matches:
        return name
    if len(matches) > 1:
        raise WorldError("ambiguous dimension spelling: %s" % name)
    return matches[0]


def level_file(directory):
    """Find the actual header spelling without folding dimension names."""
    default = os.path.join(directory, "level.dat")
    if os.name == "nt":
        return default if os.path.isfile(default) else None
    if not os.path.isdir(directory):
        return None
    with os.scandir(directory) as listing:
        headers = [e.path for e in listing if e.name.casefold() == "level.dat" and e.is_file()]
    if len(headers) > 1:
        raise WorldError("multiple level.dat files in %s" % directory)
    return headers[0] if headers else None


def inside_world(directory) -> bool:
    """Check a destination before creating folders, including linked parents."""
    root = Path(directory).resolve()
    return any(level_file(path) for path in (root, *root.parents))


def validate_output_name(path) -> None:
    """Reject names Win32 would reinterpret, even before the file exists."""
    if os.name != "nt":
        return
    name = Path(path)
    prefix = Path()
    for part in name.parts:
        prefix /= part
        if part in (name.anchor, ".."):
            continue
        if (part.endswith((".", " ")) or ":" in part
                or re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])", part.split(".")[0])):
            raise ValueError("ambiguous Windows output path: %s" % path)
        # NTFS may assign this name to a different file *after* preflight.
        # Keep existing short directory prefixes (notably Windows TEMP), but
        # never create a prospective alias or replace a file via its alias.
        if re.fullmatch(r"[^.]{0,6}~[0-9]+(?:\.[^.]{1,3})?", part) and len(part.split(".")[0]) <= 8:
            if not prefix.exists() or (prefix == name and prefix.resolve().name.casefold() != part.casefold()):
                raise ValueError("ambiguous Windows short output name: %s" % path)


def protected_world_path(path) -> bool:
    """Protect game data from both atomic replacement and append operations."""
    target = Path(path)
    resolved = target.resolve()
    for candidate in (target, resolved):
        if (candidate.name.casefold() in {"level.dat", "level.dat_old", "session.lock"}
                or candidate.suffix.casefold() in {".mca", ".mcr"}):
            return True
    if inside_world(target.parent) or (target.is_symlink() and inside_world(resolved.parent)):
        return True
    if not resolved.is_file():
        return False
    # A different backup from the active input is still user data. Inspect
    # archives with other extensions too, without extracting any members.
    if resolved.suffix.casefold() == ".zip" or target.suffix.casefold() == ".zip":
        return True
    if zipfile.is_zipfile(resolved):
        try:
            with zipfile.ZipFile(resolved) as archive:
                return any(name.replace("\\", "/").rpartition("/")[2].casefold() == "level.dat"
                           for name in archive.namelist())
        except (zipfile.BadZipFile, zipfile.LargeZipFile):
            return True
    return False


def ensure_output_target(path):
    """Check both before staging and immediately before publishing a file."""
    target = Path(path)
    validate_output_name(target)
    if target.is_symlink():
        raise ValueError("output must not be a symbolic link: %s" % target)
    if protected_world_path(target):
        raise ValueError("cannot overwrite Minecraft save data: %s" % target)
    return target


class ScanCancelled(Exception):
    """Raised when a caller cancels a long scan."""


class ScanStats:
    """Counters for one scan (thread-safe: parallel region parsing updates it)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.regions = 0
        self.chunks = 0
        self.chunks_skipped = 0
        self.chunks_parsed = 0
        self.parse_errors = 0
        self.invalid_positions = 0  # Incomplete coordinates that could match a strict point.
        self.tile_entities = 0

    def add(self, **values):
        with self._lock:
            for key, value in values.items():
                setattr(self, key, getattr(self, key) + value)

    def to_dict(self):
        return {
            "regions": self.regions,
            "chunks": self.chunks,
            "chunks_skipped": self.chunks_skipped,
            "chunks_parsed": self.chunks_parsed,
            "parse_errors": self.parse_errors,
            "tile_entities": self.tile_entities,
        }


class WorldError(ValueError):
    """Raised when a world/backup source cannot be opened."""


class WorldSource:
    """Abstract access to a world save (directory or zip), read-only."""

    kind = "unknown"

    def __init__(self, path: str):
        self.path = path

    def read(self, relpath: str) -> bytes:  # pragma: no cover - interface
        raise NotImplementedError

    def exists(self, relpath: str) -> bool:  # pragma: no cover - interface
        raise NotImplementedError

    def entries(self) -> List[str]:  # pragma: no cover - interface
        raise NotImplementedError

    @property
    def name(self) -> str:
        base = os.path.basename(self.path.rstrip("\\/"))
        if base.lower().endswith(".zip"):
            base = base[:-4]
        return base

    # -- dimensions -------------------------------------------------------
    def dims(self) -> Dict[str, str]:
        """Map dimension name -> dimension root prefix ("" for the overworld)."""
        raise NotImplementedError

    def region_entries(self, dim: str) -> List[Tuple[str, int, int]]:
        """List (relpath, region_x, region_z) for a dimension."""
        raise NotImplementedError

    def physical_dimension(self, dim: str) -> str:
        """Return a stable label for the actual dimension directory."""
        return dim

    def dimension_choices(self, requested):
        """Expose spelling collisions for explicitly requested nested paths only."""
        labels = list(self.dims())
        for name in requested or ():
            if "/" in name and name not in _CHILD_FOLDERS:
                labels.extend(self._nested_spellings(name))
        return list(dict.fromkeys(labels))

    def _nested_spellings(self, name):
        return ()

    def _dimension_belongs_here(self, dim: str) -> bool:
        """A child save owns its region files, including its own dimensions."""
        if dim == "overworld":
            return True
        dim = _dimension_folder(dim)
        if not dim or "\\" in dim or os.path.isabs(dim) or os.path.splitdrive(dim)[0]:
            return False
        parts = dim.split("/")
        if any(part in ("", ".", "..") or os.path.splitdrive(part)[0] for part in parts):
            return False
        return not any(self.exists("/".join(parts[:i]) + "/level.dat")
                       for i in range(1, len(parts) + 1))

    def open_region(self, relpath: str) -> RegionFile:
        return RegionFile(self.read(relpath), label=relpath)

    @cached_property
    def level_root(self) -> dict:
        """Read Data and the sibling FML tag once per opened world."""
        raw = nbt.load_bytes(self.read("level.dat")) if self.exists("level.dat") else {}
        return raw if isinstance(raw, dict) else {}

    def level_info(self) -> dict:
        data = self.level_root.get("Data", self.level_root)
        return data if isinstance(data, dict) else {}


class DirectoryWorld(WorldSource):
    kind = "directory"

    def __init__(self, root: str):
        super().__init__(root)
        if not os.path.isdir(root):
            raise WorldError("not a directory: %s" % root)

    def _abs(self, relpath: str) -> str:
        path = os.path.join(self.path, relpath.replace("/", os.sep))
        if relpath.rpartition("/")[2] == "level.dat":
            return level_file(os.path.dirname(path)) or path
        return path

    def read(self, relpath: str) -> bytes:
        with open(self._abs(relpath), "rb") as handle:
            return handle.read()

    def exists(self, relpath: str) -> bool:
        return os.path.isfile(self._abs(relpath))

    def entries(self) -> List[str]:
        found = []
        for root, _dirs, files in os.walk(self.path):
            for filename in files:
                full = os.path.join(root, filename)
                found.append(os.path.relpath(full, self.path).replace(os.sep, "/"))
        return found

    def _region_folder(self, dim):
        if not self._dimension_belongs_here(dim):
            return None
        prefix = "" if dim == "overworld" else _dimension_folder(dim) + "/"
        folder = self._abs(prefix)
        if not os.path.isdir(folder):
            return None
        # Keep the original spelling on case-sensitive filesystems.
        with os.scandir(folder) as entries:
            matches = [item.name for item in entries
                       if item.name.casefold() == "region" and item.is_dir()]
        if len(matches) > 1:
            raise WorldError("multiple region directories for %s" % dim)
        return prefix + matches[0] if matches else None

    @cached_property
    def _folders(self):
        folders, physical = {}, {}
        for folder in [""] + sorted(os.listdir(self.path)):
            dim = _dimension_label(folder)
            path = self._region_folder(dim)
            if not path:
                continue
            identity = os.path.realpath(self._abs(path))
            if identity not in physical:
                physical[identity] = dim
                folders[dim] = path
        return folders, physical

    def _nested_spellings(self, name):
        # Walk only matching components. A second spelling matters even if the
        # caller selected the first exactly: both must survive on replay.
        if not self._dimension_belongs_here(name):
            return ()
        parents = [""]
        for part in name.split("/"):
            children = []
            for parent in parents:
                with os.scandir(self._abs(parent)) as entries:
                    for item in entries:
                        if item.name.casefold() != part.casefold() or not item.is_dir():
                            continue
                        child = parent + "/" + item.name if parent else item.name
                        if not self.exists(child + "/level.dat"):
                            children.append(child)
            parents = children
        return sorted(child for child in parents if self._region_folder(child))

    def physical_dimension(self, dim):
        if dim == "0":
            return "overworld"
        folders, physical = self._folders
        if dim in folders or dim in _CHILD_FOLDERS:
            return dim
        if "/" in dim:
            dim = _spelling(dim, self._nested_spellings(dim))
        path = self._region_folder(dim)
        if path is None:
            return dim
        # On NTFS the long, short and differently cased spellings can all
        # open the same region directory. Never let it vote or count twice.
        return physical.setdefault(os.path.realpath(self._abs(path)), dim)

    def dims(self) -> Dict[str, str]:
        return {dim: _dimension_folder(dim) for dim in self._folders[0]}

    def region_entries(self, dim: str) -> List[Tuple[str, int, int]]:
        if dim == "0":
            dim = "overworld"
        path = self._folders[0].get(dim)
        if not path and dim not in _CHILD_FOLDERS:
            path = self._region_folder(dim)
        if not path:
            return []
        region_dir = self._abs(path)
        found = []
        for filename in sorted(os.listdir(region_dir)):
            match = REGION_FILE_RE.fullmatch(filename)
            if match:
                found.append(
                    (path + "/" + filename, int(match.group(1)), int(match.group(2)))
                )
        return found


class ZipWorld(WorldSource):
    kind = "zip-backup"

    def __init__(self, path: str, world_root: Optional[str] = None):
        super().__init__(path)
        if not os.path.isfile(path):
            raise WorldError("not a file: %s" % path)
        self._zip = zipfile.ZipFile(path)
        # ZipFile.open(name) selects the last copy of an updated member.
        # Index each name once so that copy is never counted twice.
        self._names = dict.fromkeys(self._zip.namelist())
        try:
            self._headers = {}
            for name in self._names:
                if "\\" in name:
                    leaf = name.replace("\\", "/").rsplit("/", 1)[-1]
                    if leaf.casefold() == "level.dat" or REGION_FILE_RE.fullmatch(leaf):
                        raise WorldError("ambiguous backup path: %s" % name)
                folder, sep, base = name.rpartition("/")
                if base.casefold() == "level.dat":
                    key = folder + sep + "level.dat"
                    if key in self._headers:
                        raise WorldError("multiple level.dat files in %s" % (folder or "backup root"))
                    self._headers[key] = name
            self._folded_headers = {key.casefold() for key in self._headers}
            self._world_root = world_root or self._detect_world_root(self._headers)
            for key in self._headers:
                # An alternate spelling such as child/./level.dat must not
                # make child/region appear to belong to the enclosing world.
                if key.startswith(self._world_root) and any(
                        part in ("", ".", "..") for part in key[len(self._world_root):].split("/")):
                    raise WorldError("ambiguous level.dat path: %s" % key)
        except WorldError:
            self._zip.close()
            raise

    @staticmethod
    def _detect_world_root(names: Iterable[str]) -> str:
        candidates = sorted(
            name[: -len("level.dat")] for name in names if name.rpartition("/")[2].casefold() == "level.dat"
        )
        if not candidates:
            raise WorldError("backup does not contain a level.dat")
        # A child save must not win over the enclosing world just because
        # the enclosing world's overworld happens to have no region files.
        if not candidates[0]:
            return ""
        top = []
        for root in candidates:
            if any(root.startswith(parent) for parent in top):
                continue
            top.append(root)
            if len(top) > 1:
                raise WorldError("backup contains multiple worlds (%s, %s), select a single-world "
                                 "backup or save directory" % (top[0], top[1]))
        return top[0]

    def read(self, relpath: str) -> bytes:
        key = self._world_root + relpath
        with self._zip.open(self._headers.get(key, key)) as handle:
            return handle.read()

    def exists(self, relpath: str) -> bool:
        key = self._world_root + relpath
        if (relpath.endswith("/level.dat") and key not in self._headers
                and key.casefold() in self._folded_headers):
            raise WorldError("ambiguous spelling of a child world directory: %s" % relpath)
        return key in self._headers or key in self._names

    def entries(self) -> List[str]:
        prefix = self._world_root
        entries = []
        for name in self._names:
            if name.startswith(prefix):
                entries.append(name[len(prefix):])
            elif (name[:len(prefix)].casefold() == prefix.casefold()
                  and REGION_DIR_RE.match(name, len(prefix))):
                # A directory backup cannot represent two case variants of
                # this root on Windows. Do not silently discard its regions.
                raise WorldError("ambiguous spelling of backup world root: %s" % name)
        return entries

    @cached_property
    def _regions(self) -> Dict[str, List[Tuple[str, int, int]]]:
        # Archive member order must not change the version vote or --limit.
        # Index once and visit each dimension in the same order as a directory.
        groups, spellings, excluded = {}, {}, set()
        for rest in self.entries():
            folder = REGION_DIR_RE.match(rest)
            if not folder:
                continue
            if folder["dir"] and any(part in ("", ".", "..") for part in folder["dir"].split("/")):
                raise WorldError("ambiguous region path: %s" % rest)
            dim = _dimension_label(folder["dir"])
            if dim in excluded:
                continue
            # Validate the parent save's dimensions only. An independent
            # child save's layout must not affect the parent lookup.
            if dim not in groups and not self._dimension_belongs_here(dim):
                excluded.add(dim)
                continue
            if spellings.setdefault(dim, folder[0]) != folder[0]:
                raise WorldError("multiple region directories for %s" % dim)
            regions = groups.setdefault(dim, [])
            match = REGION_FILE_RE.fullmatch(rest, folder.end())
            if match:
                regions.append((rest, int(match[1]), int(match[2])))
        order = sorted(groups, key=_dimension_folder)
        return {dim: sorted(groups[dim]) for dim in order}

    def dims(self) -> Dict[str, str]:
        # As in DirectoryWorld, nested folders require an explicit dimension.
        return {dim: _dimension_folder(dim) for dim in self._regions if "/" not in _dimension_folder(dim)}

    def physical_dimension(self, dim):
        if dim == "0":
            return "overworld"
        if "/" in dim and dim not in _CHILD_FOLDERS:
            return _spelling(dim, self._regions)
        return dim

    def _nested_spellings(self, name):
        return (dim for dim in self._regions if dim.casefold() == name.casefold())

    def region_entries(self, dim: str) -> List[Tuple[str, int, int]]:
        return list(self._regions.get("overworld" if dim == "0" else dim, ()))


def open_world(path: str) -> WorldSource:
    """Open a save directory or a GTNH backup zip."""
    path = os.path.expanduser(path)
    if os.path.isdir(path):
        return DirectoryWorld(path)
    if os.path.isfile(path) and path.lower().endswith(".zip"):
        return ZipWorld(path)
    raise WorldError("unsupported world source: %s" % path)


def discover_worlds(path: str) -> List[WorldSource]:
    """Discover save directories below *path* (a save, a saves folder, or an instance)."""
    path = os.path.expanduser(path)
    if os.path.isdir(path):
        if level_file(path):
            return [DirectoryWorld(path)]
        result = []
        for name in sorted(os.listdir(path)):
            candidate = os.path.join(path, name)
            if level_file(candidate):
                result.append(DirectoryWorld(candidate))
        if result:
            return result
        nested = []
        for name in sorted(os.listdir(path)):
            candidate = os.path.join(path, name)
            if os.path.isdir(candidate):
                for child in sorted(os.listdir(candidate)):
                    world = os.path.join(candidate, child)
                    if level_file(world):
                        nested.append(DirectoryWorld(world))
        return nested
    if os.path.isfile(path) and path.lower().endswith(".zip"):
        return [ZipWorld(path)]
    raise WorldError("unsupported path: %s" % path)


def read_tile_entity(world: WorldSource, dim: str, pos: Tuple[int, int, int]):
    """Find the tile entity at an absolute block position inside a dimension."""
    return next(iter_tile_entities_at(world, dim, pos), None)


def _regions_by_position(world, dim):
    """Point and bulk reads must agree on physical files, including mixed-case ZIP members."""
    seen = set()
    for path, rx, rz in world.region_entries(dim):
        if (rx, rz) in seen:
            raise WorldError("multiple region files for %s (%d,%d)" % (dim, rx, rz))
        seen.add((rx, rz))
        yield path, rx, rz


def iter_tile_entities_at(world: WorldSource, dim: str, pos: Tuple[int, int, int], *,
                          verify=None, check_header=False, observe_vote=None):
    """A strict lookup checks every slot that could contain a misplaced record.

    Browsing only opens the addressed chunk. Passing a ScanStats collector
    requests complete coverage and lets callers distinguish damage from absence.
    """
    if dim == "0":
        dim = "overworld"
    if not world._dimension_belongs_here(dim):
        return
    if verify is not None:
        for (_, _, _, te), eligible in iter_scan_rows(world, [dim], stats=verify):
            if eligible and observe_vote is not None:
                observe_vote(te)
            actual = _block_position(te)
            if actual == pos:
                yield te
            elif actual is None and _could_match(te, pos):
                verify.add(invalid_positions=1)
        return
    x, y, z = pos
    chunk_x, chunk_z = x >> 4, z >> 4
    region_x, region_z = chunk_x >> 5, chunk_z >> 5
    paths = [path for path, rx, rz in _regions_by_position(world, dim)
             if (rx, rz) == (region_x, region_z)]
    if not paths:
        return
    region = world.open_region(paths[0])
    chunk = region.read_chunk_nbt(chunk_x, chunk_z)
    if chunk is None:
        return
    if check_header:
        level = level_of(chunk)
        header = level.get("xPos"), level.get("zPos")
        if not all(type(value) is int for value in header) or header != (chunk_x, chunk_z):
            raise WorldError("chunk header does not match physical slot in %s" % dim)
        entities = level.get("TileEntities", [])
        if not isinstance(entities, list) or any(not isinstance(te, dict) for te in entities):
            raise WorldError("invalid TileEntities list in %s" % dim)
    for te in tile_entities_of(chunk):
        actual = _block_position(te)
        if check_header:
            if actual is None and _could_match(te, pos):
                raise WorldError("incomplete coordinates at %s in %s" % (list(pos), dim))
            if actual is not None and (actual[0] >> 4, actual[2] >> 4) != (chunk_x, chunk_z):
                raise WorldError("misplaced tile entity in %s" % dim)
        if actual == pos:
            yield te


def _region_tasks(world, dims, bounds):
    """Clip inclusive block bounds to local chunk coordinates in each relevant region."""
    if bounds is not None:
        x0, z0, x1, z1 = (bounds[i] >> 4 for i in (0, 2, 3, 5))
    for dim in dims:
        for path, rx, rz in _regions_by_position(world, dim):
            window = None
            if bounds is not None:
                left, top = rx * 32, rz * 32
                if x1 < left or x0 > left + 31 or z1 < top or z0 > top + 31:
                    continue
                window = (max(0, x0 - left), max(0, z0 - top),
                          min(31, x1 - left), min(31, z1 - top))
            yield dim, path, window


def _selected_slots(region, window):
    if window is None:
        yield from region.iter_slots()
        return
    x0, z0, x1, z1 = window
    for z in range(z0, z1 + 1):
        for x in range(x0, x1 + 1):
            slot = (z << 5) | x
            if region.slot_info(slot) is not None:
                yield slot


def _could_match(te, pos):
    """A valid differing coordinate is enough to rule out this position."""
    if not isinstance(te, dict):
        return True
    for key, expected in zip(("x", "y", "z"), pos):
        value = te.get(key)
        if (type(value) is int or type(value) is float and value.is_integer()) and value != expected:
            return False
    return True


def _block_position(te):
    if isinstance(te, dict):
        x, y, z = te.get("x"), te.get("y"), te.get("z")
        if type(x) is type(y) is type(z) is int:
            return x, y, z
        # Use the same coordinate equality as offline and snapshot indexes.
        if all(type(v) is int or type(v) is float and v.is_integer() for v in (x, y, z)):
            return int(x), int(y), int(z)
    return None


def _iter_region(
    world: WorldSource, dim: str, relpath: str, needle: ChunkNeedle = None, stats=None, cancel=None,
    window=None,
):
    if stats is not None:
        stats.add(regions=1)
    region = world.open_region(relpath)
    filename = REGION_FILE_RE.fullmatch(relpath.rsplit("/", 1)[-1])
    region_pos = (int(filename[1]), int(filename[2])) if filename else None
    needles = (needle,) if isinstance(needle, bytes) else needle
    for slot in _selected_slots(region, window):
        if cancel is not None and cancel.is_set():
            raise ScanCancelled()
        if stats is not None:
            stats.add(chunks=1)
        try:
            raw = region.read_slot_bytes(slot)
        except Exception:
            if stats is not None:
                stats.add(parse_errors=1)
            continue
        if raw is None:
            # iter_slots() excludes empty slots. A populated slot with no
            # readable payload is a gap, even when compression never ran.
            if stats is not None:
                stats.add(parse_errors=1)
            continue
        if needles and not any(key in raw for key in needles):
            if stats is not None:
                stats.add(chunks_skipped=1)
            continue
        try:
            chunk = nbt.parse_nbt(raw)
            if not isinstance(chunk, dict) or not isinstance(chunk.get("Level", chunk), dict):
                raise nbt.NbtError("invalid chunk level")
            level = level_of(chunk)
            entities = level.get("TileEntities", [])
            if not isinstance(entities, list):
                raise nbt.NbtError("invalid TileEntities list")
        except Exception:
            if stats is not None:
                stats.add(parse_errors=1)
            continue
        if stats is not None:
            stats.add(chunks_parsed=1)
        chunk_x = level.get("xPos")
        chunk_z = level.get("zPos")
        # A misplaced chunk or entity is still useful for inspection, but
        # position-based queries cannot establish absence from this evidence.
        expected = ((region_pos[0] * 32 + slot % 32, region_pos[1] * 32 + slot // 32)
                    if region_pos is not None else None)
        aligned = type(chunk_x) is int and type(chunk_z) is int and (chunk_x, chunk_z) == expected
        if stats is not None and expected is not None and not aligned:
            stats.add(parse_errors=1)
        # Look only at this already decoded chunk. Duplicate/invalid positions
        # must not cast a version vote even when outside the requested box.
        counts = Counter(map(_block_position, entities)) if len(entities) > 1 else None
        for te in entities:
            if not isinstance(te, dict):
                if stats is not None:
                    stats.add(parse_errors=1)
                continue
            pos = _block_position(te)
            if stats is not None:
                stats.add(tile_entities=1)
                if (region_pos is not None and pos is not None
                        and (pos[0] >> 4, pos[2] >> 4) != expected):
                    stats.add(parse_errors=1)
            unique = (aligned and pos is not None and (pos[0] >> 4, pos[2] >> 4) == expected
                      and (counts is None or counts[pos] == 1))
            yield (dim, chunk_x, chunk_z, te), unique


def iter_tile_entities(
    world: WorldSource, dims: List[str], needle: ChunkNeedle = None, jobs: int = 1,
    stats=None, cancel=None, progress=None, bounds=None,
):
    """Yield (dim, chunk_x, chunk_z, tile_entity) for every tile entity in the dimensions."""
    for row, _ in iter_scan_rows(world, dims, needle, jobs, stats, cancel, progress, bounds):
        yield row


def iter_scan_rows(
    world: WorldSource, dims: List[str], needle: ChunkNeedle = None, jobs: int = 1,
    stats=None, cancel=None, progress=None, bounds=None,
):
    """Yield (row, can_vote) without modifying any of the original NBT fields.

    When ``needle`` is given, chunks containing none of the requested byte strings are skipped
    before NBT parsing (a large speed-up on big dimensions). ``jobs > 1`` parses region
    files in parallel threads (directory worlds only; zip backups stay sequential).
    Optional bounds restrict I/O to intersecting chunks. The collector applies
    the exact block coordinates to the tile entities inside those chunks.
    """
    if cancel is not None and cancel.is_set():
        raise ScanCancelled()
    if jobs <= 1 and progress is None:
        # A limited serial scan may finish before a later dimension is needed.
        for dim, path, window in _region_tasks(world, dims, bounds):
            yield from _iter_region(world, dim, path, needle, stats, cancel, window)
        return
    tasks = list(_region_tasks(world, dims, bounds))
    total = len(tasks)
    if jobs <= 1 or world.kind != "directory" or len(tasks) <= 1:
        for index, (dim, relpath, window) in enumerate(tasks):
            yield from _iter_region(world, dim, relpath, needle, stats, cancel, window)
            if progress is not None:
                progress(index + 1, total)
        return
    from collections import deque
    from concurrent.futures import ThreadPoolExecutor

    def parse(task):
        return list(_iter_region(world, task[0], task[1], needle, stats, cancel, task[2]))

    # Keep completed regions bounded when extraction is slower than parsing.
    # Consume futures in source order regardless of worker completion order.
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        pending = deque(pool.submit(parse, task) for task in tasks[:jobs])
        for done in range(1, total + 1):
            yield from pending.popleft().result()
            if progress is not None:
                progress(done, total)
            if cancel is not None and cancel.is_set():
                raise ScanCancelled()
            next_task = done + jobs - 1
            if next_task < total:
                pending.append(pool.submit(parse, tasks[next_task]))
