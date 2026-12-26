#!/usr/bin/env python3
"""Build a machine profile from a GTNH ``mods/`` directory.

Examples::

    # GTNH 2.9.0 (writes gtnh_save_inspector/data/profiles/gtnh-2.9.0.json)
    python scripts/build_gtnh_schema.py \
        --mods "E:/MC/HCML/.minecraft/versions/GT New Horizons 2.9.0/mods" \
        --pack 2.9.0 \
        --version-root "E:/MC/HCML/.minecraft/versions/GT New Horizons 2.9.0" \
        --out gtnh_save_inspector/data/profiles/gtnh-2.9.0.json \
        --report build/profiles/gtnh-2.9.0-report.txt

Run it again whenever the pack updates; the profile is the only input the
inspector needs at runtime.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gtnh_schema.build import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
