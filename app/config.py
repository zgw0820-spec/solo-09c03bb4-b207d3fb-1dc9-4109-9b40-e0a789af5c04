"""Path layout and QEMU binary resolution.

Everything the service reads or writes lives under ``DATA_DIR``:

* ``bases/``   - the two selectable receiver-side sample RAW chassis images
                  (plus ``manifest.json`` with filename + SHA-256 metadata)
* ``source/``   - the read-only source chain: one qcow2 top layer backed by a
                  RAW source chassis
* ``jobs/``     - per-attempt working material (materialised source RAW,
                  run payloads, ``meta.json``)
* ``receive/``  - per-attempt simulated receiver directory: the moved
                  ``diff.qcow2`` together with the selected chassis copy and
                  the read-back RAW used for verification
* ``artifacts/last/`` - the latest *successful* downloadable differential
                  disk and its ``artifact.json`` companion metadata
* ``state/``    - append-only attempt log
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _resolve_data_dir() -> Path:
    raw = os.environ.get("GSB_DATA_DIR") or os.environ.get("DATA_DIR")
    return Path(raw).expanduser().resolve() if raw else (PROJECT_ROOT / "data").resolve()


DATA_DIR: Path = _resolve_data_dir()

BASES_DIR = DATA_DIR / "bases"
SOURCE_DIR = DATA_DIR / "source"
JOBS_DIR = DATA_DIR / "jobs"
RECEIVE_DIR = DATA_DIR / "receive"
ARTIFACT_DIR = DATA_DIR / "artifacts" / "last"
STATE_DIR = DATA_DIR / "state"

SOURCE_BASE_RAW = SOURCE_DIR / "source-base.raw"
SOURCE_DISK_QCOW2 = SOURCE_DIR / "source-disk.qcow2"
BASE_MANIFEST = BASES_DIR / "manifest.json"
SOURCE_MANIFEST = SOURCE_DIR / "source-manifest.json"
LAST_ARTIFACT_JSON = ARTIFACT_DIR / "artifact.json"
LAST_DIFF_QCOW2 = ARTIFACT_DIR / "diff.qcow2"
ATTEMPTS_LOG = STATE_DIR / "attempts.jsonl"

# The fixture disk is 64 MiB and every comparison/write block is one qcow2
# cluster (64 KiB), so block boundaries are always cluster aligned.
DISK_VIRTUAL_SIZE = 64 * 1024 * 1024
CLUSTER_SIZE = 64 * 1024
BLOCK_SIZE = CLUSTER_SIZE


def _resolve_qemu(name: str, env_var: str) -> str:
    explicit = os.environ.get(env_var)
    if explicit:
        return explicit
    return shutil.which(name) or name


QEMU_IMG: str = _resolve_qemu("qemu-img", "QEMU_IMG")
QEMU_IO: str = _resolve_qemu("qemu-io", "QEMU_IO")


def ensure_dirs() -> None:
    for directory in (
        DATA_DIR,
        BASES_DIR,
        SOURCE_DIR,
        JOBS_DIR,
        RECEIVE_DIR,
        ARTIFACT_DIR,
        STATE_DIR,
    ):
        directory.mkdir(parents=True, exist_ok=True)
