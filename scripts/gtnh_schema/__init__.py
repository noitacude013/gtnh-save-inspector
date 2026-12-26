"""Build-time tooling that turns GTNH mod jars into a machine profile.

This package is *not* imported at runtime by the inspector; only the generated
profile JSON files under ``gtnh_save_inspector/data/profiles/`` are shipped.
Keeping the build tools separate means the inspector stays dependency-free and
the schema can be regenerated for any GTNH version without touching the app.
"""

from __future__ import annotations

__all__ = ["classfile", "bytecode", "nbt_scan", "build"]
