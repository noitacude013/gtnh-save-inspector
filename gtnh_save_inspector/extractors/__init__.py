"""Extractor registry: add new machines here (see docs/extractors.md).

The built-in chain is deliberately short:

* ``SchemaExtractor`` handles every machine described by the installed pack
  profile (all GregTech meta tile entities, including single machines and
  hatches) using the generated NBT schema.
* ``GenericGTMultiblockExtractor`` is the fallback for machines whose pack has
  no profile installed; it only recognises the multi-block progress pair and
  no longer claims basic machines.
* ``GTMachineExtractor`` is the last-resort label for any other GT tile entity.
"""

from __future__ import annotations

from typing import List, Optional

from .base import Extractor
from .generic import GenericGTMultiblockExtractor, GTMachineExtractor
from .schema import SchemaExtractor

EXTRACTORS: List[Extractor] = [
    SchemaExtractor(),
    GenericGTMultiblockExtractor(),
    GTMachineExtractor(),
]

# Sorted by priority (lower first) once at import time.
EXTRACTORS.sort(key=lambda extractor: extractor.priority)

_UNSET = object()


def find_extractor(te: dict, machine=_UNSET, profile=None) -> Optional[Extractor]:
    """Return the first extractor matching a tile entity, or None.

    ``machine``/``profile`` may be supplied when the caller already resolved
    the tile entity (a scan iterates thousands of them): the schema extractor
    then reuses the resolution instead of looking it up again.
    """
    resolved = None if machine is _UNSET else machine
    for extractor in EXTRACTORS:
        if machine is _UNSET:
            matched = extractor.matches(te)
        else:
            matched = extractor.matches_resolved(te, resolved, profile)
        if matched:
            return extractor
    return None


def extractor_names() -> List[str]:
    return [extractor.name for extractor in EXTRACTORS]
