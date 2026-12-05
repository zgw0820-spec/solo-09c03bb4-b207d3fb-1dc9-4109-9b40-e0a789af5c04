#!/usr/bin/env python3
"""Assemble the GSB drill x86 boot sector (app/guest/boot.asm).

Uses NASM if available (``NASM`` env var or PATH).  The assembled flat binary
is written to ``app/guest/boot-sector.bin`` (exactly 512 bytes with the
0xAA55 boot signature).  The Docker image runs this script at build time;
the repository also carries the assembled ``boot-sector.bin`` so the service
can run without a local assembler.

Usage:
    python scripts/build_guest.py [--asm PATH] [--out PATH]
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ASM = PROJECT_ROOT / "app" / "guest" / "boot.asm"
DEFAULT_OUT = PROJECT_ROOT / "app" / "guest" / "boot-sector.bin"


def find_nasm() -> str:
    return os.environ.get("NASM") or shutil.which("nasm") or "nasm"


def main() -> int:
    parser = argparse.ArgumentParser(description="Build the GSB drill boot sector")
    parser.add_argument("--asm", type=Path, default=DEFAULT_ASM)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args()

    nasm = find_nasm()
    cmd = [nasm, "-f", "bin", str(args.asm), "-o", str(args.out)]
    print("+", " ".join(cmd))
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.stdout:
        print(proc.stdout)
    if proc.returncode != 0:
        print(proc.stderr, file=sys.stderr)
        return proc.returncode

    data = args.out.read_bytes()
    if len(data) != 512:
        print(f"ERROR: boot sector is {len(data)} bytes, expected exactly 512", file=sys.stderr)
        return 2
    if data[510:512] != b"\x55\xaa":
        print("ERROR: missing 0xAA55 boot signature at sector end", file=sys.stderr)
        return 2
    tokens = [b"GSB-DRILL-MARKER-V1", b"GSB-WRITE-CONFIRM", b"GSB-READBACK-MARKER", b"GSB-READBACK-OK"]
    missing = [t.decode() for t in tokens if t not in data]
    if missing:
        print(f"ERROR: assembled sector missing protocol tokens: {missing}", file=sys.stderr)
        return 3
    print(f"OK: {args.out} = {len(data)} bytes, boot signature + protocol tokens present")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
