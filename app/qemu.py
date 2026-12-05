"""Subprocess wrappers around the QEMU userspace tools.

Only ``qemu-img`` and ``qemu-io`` are required (the ``qemu-utils`` Debian
package, present in the Docker image).  Every operation that mutates an image
goes through QEMU itself; this module never parses or writes qcow2 bytes by
hand.
"""
from __future__ import annotations

import json
import logging
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any, Sequence

from . import config

log = logging.getLogger("gsb.qemu")


class QemuError(RuntimeError):
    """Raised when a QEMU command exits non-zero."""

    def __init__(self, argv: Sequence[str], returncode: int, stdout: str, stderr: str):
        self.argv = list(argv)
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        detail = (stderr or stdout).strip()[-800:]
        super().__init__(
            f"QEMU command failed ({returncode}): {' '.join(self.argv[:3])}...\n{detail}"
        )


def _run(
    argv: Sequence[str],
    cwd: str | Path | None = None,
    timeout: int = 900,
) -> subprocess.CompletedProcess[str]:
    log.info("qemu: %s (cwd=%s)", " ".join(str(a) for a in argv), cwd or ".")
    proc = subprocess.run(
        [str(a) for a in argv],
        cwd=str(cwd) if cwd is not None else None,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0:
        raise QemuError(argv, proc.returncode, proc.stdout, proc.stderr)
    return proc


@lru_cache(maxsize=1)
def qemu_img_version() -> str:
    try:
        proc = _run([config.QEMU_IMG, "--version"], timeout=30)
        return proc.stdout.splitlines()[0].strip()
    except Exception as exc:  # pragma: no cover - environment diagnostic
        return f"qemu-img unavailable ({exc})"


@lru_cache(maxsize=1)
def qemu_system_version() -> str:
    """First version line of the full x86 system emulator used by the drill."""
    try:
        proc = _run([config.QEMU_SYSTEM, "--version"], timeout=30)
        return proc.stdout.splitlines()[0].strip()
    except Exception as exc:  # pragma: no cover - environment diagnostic
        return f"qemu-system unavailable ({exc})"


def qemu_system_available() -> bool:
    return "unavailable" not in qemu_system_version()


def image_info_json(path: str | Path) -> dict[str, Any]:
    """``qemu-img info --output=json`` for one image."""
    proc = _run([config.QEMU_IMG, "info", "--output=json", str(path)])
    return json.loads(proc.stdout)


def create_overlay(
    diff_name: str,
    backing_name: str,
    size_bytes: int,
    cluster_size: int,
    cwd: str | Path,
    backing_format: str = "raw",
) -> None:
    """Create a qcow2 overlay whose backing file is stored as the *bare*
    ``backing_name`` (resolved next to the overlay at read time).

    ``cwd`` is the working directory so that the backing filename recorded in
    the qcow2 is exactly the backing file name, with no absolute path.

    ``backing_format`` is the format of the backing image (``raw`` for the
    migration chassis, ``qcow2`` when the overlay layers on a product diff
    that is itself qcow2).  It is recorded as ``backing-filename-format``
    and QEMU honours it when opening the chain.
    """
    _run(
        [
            config.QEMU_IMG,
            "create",
            "-f",
            "qcow2",
            "-b",
            backing_name,
            "-F",
            backing_format,
            "-o",
            f"cluster_size={cluster_size}",
            diff_name,
            str(size_bytes),
        ],
        cwd=cwd,
    )


def convert_to_raw(
    src: str | Path,
    dst: str | Path,
    src_format: str | None = None,
    timeout: int = 1800,
) -> str:
    """Materialise an image chain (qcow2 + backing RAW) to a plain RAW file."""
    argv = [config.QEMU_IMG, "convert"]
    if src_format:
        argv += ["-f", src_format]
    argv += ["-O", "raw", str(src), str(dst)]
    proc = _run(argv, timeout=timeout)
    return proc.stdout + proc.stderr


def compare_images(a: str | Path, b: str | Path) -> tuple[int, str]:
    """``qemu-img compare``. Returns (returncode, combined output).

    Exit code 0 means the images are identical, 1 means differences, and >=2
    is an error.
    """
    proc = subprocess.run(
        [config.QEMU_IMG, "compare", str(a), str(b)],
        capture_output=True,
        text=True,
        timeout=1800,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def io_write_file(
    image: str | Path,
    payload: str | Path,
    offset: int,
    length: int,
    timeout: int = 1800,
) -> str:
    """Write *exact* ``length`` bytes from ``payload`` at ``offset`` into
    ``image`` using ``qemu-io write -s <file>`` (QEMU block layer pwrite).

    Used to populate the differential overlay with the source disk's blocks
    that differ from the selected chassis.
    """
    command = f"write -s {payload} {int(offset)} {int(length)}"
    proc = _run([config.QEMU_IO, "-c", command, str(image)], timeout=timeout)
    return proc.stdout + proc.stderr


def io_write_zeroes(
    image: str | Path,
    offset: int,
    length: int,
    timeout: int = 600,
) -> str:
    """Explicit zero write through the QEMU block layer."""
    command = f"write -z {int(offset)} {int(length)}"
    proc = _run([config.QEMU_IO, "-c", command, str(image)], timeout=timeout)
    return proc.stdout + proc.stderr
