"""Path layout and QEMU binary resolution.

Everything the service reads or writes lives under ``DATA_DIR``:

* ``bases/``   - the two selectable receiver-side sample RAW chassis images
                  (plus ``manifest.json`` with filename + SHA-256 metadata)
* ``source/``   - the read-only source chain: one qcow2 top layer backed by a
                  RAW source chassis (sector 0 carries the drill boot guest)
* ``jobs/``     - per-attempt working material (materialised source RAW,
                  run payloads, ``meta.json``)
* ``receive/``  - per-attempt simulated receiver directory: the moved
                  ``diff.qcow2`` together with the selected chassis copy and
                  the read-back RAW used for verification
* ``artifacts/last/`` - the latest *successful* downloadable differential
                  disk and its ``artifact.json`` companion metadata
* ``artifacts/products/<product-id>/`` - every published sample product
                  (one directory per successful migration) with ``diff.qcow2``
                  and ``product.json``; ``index.json`` is the catalogue used by
                  the boot-drill page
* ``drills/<drill-id>/`` - one two-round QEMU boot drill: the temporary drill
                  overlay + copied chain (disk images deleted after the run)
                  plus ``report.json`` and per-round serial/QEMU logs
* ``state/``    - append-only attempt / drill logs
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

# Bump when the deterministic fixture layout/content changes in a way that
# requires rebuilding images already persisted in ./data.  Version 2 embeds
# the GSB two-round drill boot sector at LBA 0 of the source RAW chassis.
FIXTURE_VERSION = 2


def _resolve_data_dir() -> Path:
    raw = os.environ.get("GSB_DATA_DIR") or os.environ.get("DATA_DIR")
    return Path(raw).expanduser().resolve() if raw else (PROJECT_ROOT / "data").resolve()


DATA_DIR: Path = _resolve_data_dir()

BASES_DIR = DATA_DIR / "bases"
SOURCE_DIR = DATA_DIR / "source"
JOBS_DIR = DATA_DIR / "jobs"
RECEIVE_DIR = DATA_DIR / "receive"
ARTIFACT_DIR = DATA_DIR / "artifacts" / "last"
PRODUCTS_DIR = DATA_DIR / "artifacts" / "products"
PRODUCTS_INDEX = PRODUCTS_DIR / "index.json"
DRILLS_DIR = DATA_DIR / "drills"
STATE_DIR = DATA_DIR / "state"

SOURCE_BASE_RAW = SOURCE_DIR / "source-base.raw"
SOURCE_DISK_QCOW2 = SOURCE_DIR / "source-disk.qcow2"
BASE_MANIFEST = BASES_DIR / "manifest.json"
SOURCE_MANIFEST = SOURCE_DIR / "source-manifest.json"
LAST_ARTIFACT_JSON = ARTIFACT_DIR / "artifact.json"
LAST_DIFF_QCOW2 = ARTIFACT_DIR / "diff.qcow2"
ATTEMPTS_LOG = STATE_DIR / "attempts.jsonl"
DRILLS_LOG = STATE_DIR / "drills.jsonl"

# The tiny x86 boot-sector guest used by the two-round drill.
GUEST_DIR = Path(__file__).resolve().parent / "guest"
BOOT_SECTOR_ASM = GUEST_DIR / "boot.asm"
BOOT_SECTOR_BIN = GUEST_DIR / "boot-sector.bin"

# The fixture disk is 64 MiB and every comparison/write block is one qcow2
# cluster (64 KiB), so block boundaries are always cluster aligned.
DISK_VIRTUAL_SIZE = 64 * 1024 * 1024
CLUSTER_SIZE = 64 * 1024
BLOCK_SIZE = CLUSTER_SIZE

# Per-round QEMU boot watchdog (seconds); the web request may narrow/widen
# it within DRILL_TIMEOUT_MIN..MAX.
DRILL_TIMEOUT_MIN = 10
DRILL_TIMEOUT_MAX = 600
DRILL_DEFAULT_TIMEOUT = int(os.environ.get("GSB_DRILL_ROUND_TIMEOUT", "120"))


def _resolve_qemu(name: str, env_var: str) -> str:
    explicit = os.environ.get(env_var)
    if explicit:
        return explicit
    return shutil.which(name) or name


QEMU_IMG: str = _resolve_qemu("qemu-img", "QEMU_IMG")
QEMU_IO: str = _resolve_qemu("qemu-io", "QEMU_IO")
# Full system emulator for the x86 boot drill.  Debian's qemu-system-x86
# package installs qemu-system-x86_64 on PATH; QEMU_SYSTEM may override it
# (e.g. an unpacked tool root in a dev sandbox).
QEMU_SYSTEM: str = (
    os.environ.get("QEMU_SYSTEM")
    or shutil.which("qemu-system-x86_64")
    or shutil.which("qemu-system-i386")
    or "qemu-system-x86_64"
)
# Optional extra BIOS/data directory passed as ``-L`` (only needed when the
# emulator is extracted outside its standard Debian paths).
QEMU_BIOS_DIR: str | None = os.environ.get("QEMU_BIOS_DIR") or None
# "auto" (use KVM when /dev/kvm is accessible, else TCG), "kvm" or "tcg".
QEMU_ACCEL: str = os.environ.get("QEMU_ACCEL", "auto").strip().lower()


def ensure_dirs() -> None:
    for directory in (
        DATA_DIR,
        BASES_DIR,
        SOURCE_DIR,
        JOBS_DIR,
        RECEIVE_DIR,
        ARTIFACT_DIR,
        PRODUCTS_DIR,
        DRILLS_DIR,
        STATE_DIR,
    ):
        directory.mkdir(parents=True, exist_ok=True)
