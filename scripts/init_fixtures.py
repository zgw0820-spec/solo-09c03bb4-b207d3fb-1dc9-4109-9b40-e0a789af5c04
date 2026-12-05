#!/usr/bin/env python3
"""Generate (or rebuild) the deterministic fixture image set.

Usage:
    python scripts/init_fixtures.py [--force]

Requires qemu-img / qemu-io on PATH (or QEMU_IMG / QEMU_IO env vars).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.fixtures import ensure_fixtures  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Initialise GSB migration fixtures")
    parser.add_argument(
        "--force", action="store_true", help="rebuild images even if they exist"
    )
    args = parser.parse_args()

    manifest = ensure_fixtures(force=args.force)
    print("Fixture set ready under data/:")
    print(json.dumps(manifest, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
