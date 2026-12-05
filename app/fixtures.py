"""Generate the demo image set with QEMU.

Layout (all images live under ``DATA_DIR``):

``source/source-base.raw``
    The source-side RAW system chassis, 64 MiB, with deterministic marker
    regions and one block (at 48 MiB) that contains a distinctive pattern.

``source/source-disk.qcow2``
    The source VM disk: exactly **one qcow2 layer** backed by
    ``source-base.raw``.  The top layer applies configuration writes and,
    importantly, **explicitly zeroes the 48 MiB block** that was non-zero in
    the RAW chassis, so byte-exact reconstruction must preserve zeroed blocks.

``bases/chassis-sample-a.raw``
    Receiver sample chassis A: byte-identical content to the source RAW base
    (the same system template, under the receiver's file name).  Produces a
    small differential.

``bases/chassis-sample-b.raw``
    Receiver sample chassis B: a different template version with large
    content differences across the disk.  Produces a large differential and is
    used to exercise the transfer-byte limit rejection.

Every input image is made read-only (mode 0444) after creation.
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config, qemu
from .utils import sha256_file

SIZE = config.DISK_VIRTUAL_SIZE
B = config.BLOCK_SIZE

ALPHA_NAME = "chassis-sample-a.raw"
BETA_NAME = "chassis-sample-b.raw"
SOURCE_BASE_NAME = "source-base.raw"
SOURCE_QCOW_NAME = "source-disk.qcow2"

ALPHA_INFO: dict[str, str] = {
    "filename": ALPHA_NAME,
    "label": "样例底盘 A · 同源系统模板",
    "description": (
        "与源盘 RAW 底盘逐字节相同的接收端样例（同一套系统模板，仅文件名按接收端命名）。"
        "选择它时，差分盘只包含 qcow2 顶层的少量改动，体积最小。"
    ),
    "variant": "alpha-same-template",
    "recommended": "true",
}

BETA_INFO: dict[str, str] = {
    "filename": BETA_NAME,
    "label": "样例底盘 B · 旧版异源模板",
    "description": (
        "另一版系统模板，多个区域的内容与源底盘大面积不同。选择它时差分盘需要携带大量"
        "差异块（包括把底盘非零区域覆盖为源盘零块），体积明显更大，适合验证字节上限拦截。"
    ),
    "variant": "beta-different-template",
    "recommended": "false",
}


def _block(byte_value: int) -> bytes:
    return bytes([byte_value & 0xFF]) * B


def _marker_block(marker: bytes, fill: int = 0x00) -> bytes:
    """A full 64 KiB block beginning with ``marker`` and filled with ``fill``."""
    if len(marker) > B:
        raise ValueError("marker too long")
    return marker + bytes([fill & 0xFF]) * (B - len(marker))


def _write_at(fh, offset: int, data: bytes) -> None:
    fh.seek(offset)
    fh.write(data)


def _fill_blocks(fh, start_offset: int, block_count: int, byte_value: int) -> None:
    block = _block(byte_value)
    fh.seek(start_offset)
    for _ in range(block_count):
        fh.write(block)


def _prepare_existing(path: Path) -> None:
    """Make a read-only pre-existing image removable/overwritable."""
    if path.exists():
        os.chmod(path, 0o644)
        path.unlink()


def build_source_base(path: Path) -> None:
    """Source-side RAW chassis with deterministic, recognisable regions."""
    with open(path, "wb") as fh:
        fh.truncate(SIZE)

        # Sector 0: MBR-like sector with a template tag and boot signature.
        sector0 = bytearray(512)
        tag = b"GSB-SOURCE-BASE-V1-2024"
        sector0[64 : 64 + len(tag)] = tag
        sector0[510] = 0x55
        sector0[511] = 0xAA
        _write_at(fh, 0, bytes(sector0))

        # 1 MiB: 256 KiB file-area region, 0x11 fill + header.
        region = bytearray(_block(0x11) * 4)
        header = b"SRCBASE-V1-FILEAREA\x00"
        region[0 : len(header)] = header
        _write_at(fh, 1 << 20, bytes(region))

        # 8 MiB: 1 MiB patterned region.
        _fill_blocks(fh, 8 << 20, 16, 0x22)

        # 32 MiB: 512 KiB mid region with marker.
        region = bytearray(_block(0x77) * 8)
        header = b"SRC-MID-REGION-32M\x00"
        region[0 : len(header)] = header
        _write_at(fh, 32 << 20, bytes(region))

        # 48 MiB: one 64 KiB block full of 0xAB with a marker.
        # The qcow2 top layer will explicitly zero this block.
        region = _marker_block(b"SRC-ZERO-TARGET-BLOCK-48M\x00", fill=0xAB)
        _write_at(fh, 48 << 20, region)

        # 60 MiB: tail marker block (overwritten by the top layer).
        region = _marker_block(b"SRC-TAIL-MARKER-60M\x00", fill=0xCC)
        _write_at(fh, 60 << 20, region)

        # Scattered single-block content.
        _fill_blocks(fh, 16 << 20, 1, 0x12)
        _fill_blocks(fh, 24 << 20, 1, 0x34)
        _fill_blocks(fh, 40 << 20, 1, 0x56)


def build_beta_base(path: Path) -> None:
    """Receiver sample B: a different template with broad differences."""
    with open(path, "wb") as fh:
        fh.truncate(SIZE)

        sector0 = bytearray(512)
        tag = b"RCV-CHASSIS-BETA-V2-2023"
        sector0[64 : 64 + len(tag)] = tag
        sector0[510] = 0x55
        sector0[511] = 0xAA
        _write_at(fh, 0, bytes(sector0))

        region = bytearray(_block(0xB1) * 16)
        header = b"BETA-TEMPLATE-FILEAREA-V2\x00"
        region[0 : len(header)] = header
        _write_at(fh, 1 << 20, bytes(region))

        _fill_blocks(fh, 4 << 20, 16, 0xB2)
        _fill_blocks(fh, 10 << 20, 16, 0xB3)
        _fill_blocks(fh, 16 << 20, 16, 0xB4)
        _fill_blocks(fh, 24 << 20, 16, 0xB5)

        region = bytearray(_block(0xB6) * 16)
        header = b"BETA-MID-32M-REGION\x00"
        region[0 : len(header)] = header
        _write_at(fh, 32 << 20, bytes(region))

        _fill_blocks(fh, 40 << 20, 16, 0xB7)

        region = bytearray(_block(0xB8) * 16)
        header = b"BETA-48M-REGION-DIFF\x00"
        region[0 : len(header)] = header
        _write_at(fh, 48 << 20, bytes(region))

        _fill_blocks(fh, 56 << 20, 16, 0xB9)

        region = bytearray(_block(0xBA) * 16)
        header = b"BETA-TAIL-60M-REGION\x00"
        region[0 : len(header)] = header
        _write_at(fh, 60 << 20, bytes(region))


def build_source_top_qcow2(qcow_path: Path) -> None:
    """Create the single qcow2 layer and apply the VM's writes via QEMU."""
    # The create runs with cwd=SOURCE_DIR and uses the bare backing name, so
    # the qcow2 stores a relative backing reference (source-base.raw).
    qemu.create_overlay(
        SOURCE_QCOW_NAME,
        SOURCE_BASE_NAME,
        SIZE,
        config.CLUSTER_SIZE,
        config.SOURCE_DIR,
    )

    with tempfile.TemporaryDirectory(prefix="gsb-top-layer-") as tmp:
        tmp_dir = Path(tmp)

        def payload(name: str, data: bytes) -> Path:
            path = tmp_dir / name
            path.write_bytes(data)
            return path

        # 1 MiB block: overwrites the first block of the source file area.
        qemu.io_write_file(qcow_path, payload("c-1m.bin", _block(0x5A)), 1 << 20, B)
        # 2 MiB block: brand-new allocated block (base was zero here).
        qemu.io_write_file(qcow_path, payload("c-2m.bin", _block(0xA5)), 2 << 20, B)
        # 8 MiB region: first two clusters rewritten (a contiguous run).
        qemu.io_write_file(qcow_path, payload("c-8m-a.bin", _block(0x33)), 8 << 20, B)
        qemu.io_write_file(
            qcow_path, payload("c-8m-b.bin", _block(0x44)), (8 << 20) + B, B
        )
        # 48 MiB block: explicit zeroing of a previously non-zero base block.
        qemu.io_write_zeroes(qcow_path, 48 << 20, B)
        # 60 MiB block: a real ASCII configuration write over the tail marker.
        top_marker = _marker_block(
            b"TOP-LAYER-CONFIG-WRITE-OK-2026\x00", fill=0xE1
        )
        qemu.io_write_file(qcow_path, payload("c-60m.bin", top_marker), 60 << 20, B)
        # 16 MiB scattered block overwrite.
        qemu.io_write_file(qcow_path, payload("c-16m.bin", _block(0x99)), 16 << 20, B)
        # 56 MiB new block.
        qemu.io_write_file(qcow_path, payload("c-56m.bin", _block(0x0F)), 56 << 20, B)


def _base_entry(info: dict[str, str], path: Path) -> dict[str, Any]:
    return {
        **info,
        "size": path.stat().st_size,
        "size_mib": round(path.stat().st_size / (1024 * 1024), 2),
        "sha256": sha256_file(path),
    }


def ensure_fixtures(force: bool = False) -> dict[str, Any]:
    """Create (or reuse) the deterministic fixture set. Idempotent."""
    config.ensure_dirs()

    alpha_path = config.BASES_DIR / ALPHA_NAME
    beta_path = config.BASES_DIR / BETA_NAME
    source_base_path = config.SOURCE_BASE_RAW
    source_qcow_path = config.SOURCE_DISK_QCOW2

    required = [
        alpha_path,
        beta_path,
        source_base_path,
        source_qcow_path,
        config.BASE_MANIFEST,
        config.SOURCE_MANIFEST,
    ]
    if not force and all(p.exists() for p in required):
        try:
            return json.loads(config.BASE_MANIFEST.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass

    for path in (alpha_path, beta_path, source_base_path, source_qcow_path):
        _prepare_existing(path)
    if config.BASE_MANIFEST.exists():
        os.chmod(config.BASE_MANIFEST, 0o644)
        config.BASE_MANIFEST.unlink()
    if config.SOURCE_MANIFEST.exists():
        os.chmod(config.SOURCE_MANIFEST, 0o644)
        config.SOURCE_MANIFEST.unlink()

    # 1) Source-side RAW chassis.
    build_source_base(source_base_path)
    # 2) Receiver sample A is the same template bytes under the receiver name.
    with open(alpha_path, "wb") as dst, open(source_base_path, "rb") as src:
        shutil.copyfileobj(src, dst)
    # 3) Receiver sample B (different template).
    build_beta_base(beta_path)
    # 4) Source qcow2 one-layer chain over the source RAW base.
    build_source_top_qcow2(source_qcow_path)

    # All input images are read-only.
    for path in (source_base_path, source_qcow_path, alpha_path, beta_path):
        os.chmod(path, 0o444)

    manifest = {
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "disk_virtual_size": SIZE,
        "cluster_size": config.CLUSTER_SIZE,
        "qemu_version": qemu.qemu_img_version(),
        "bases": [
            _base_entry(ALPHA_INFO, alpha_path),
            _base_entry(BETA_INFO, beta_path),
        ],
    }
    config.BASE_MANIFEST.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.chmod(config.BASE_MANIFEST, 0o444)

    source_manifest = {
        "created_at": manifest["created_at"],
        "source_base": {
            "filename": SOURCE_BASE_NAME,
            "path": str(source_base_path),
            "size": source_base_path.stat().st_size,
            "sha256": sha256_file(source_base_path),
            "mode": "0444",
        },
        "source_disk_qcow2": {
            "filename": SOURCE_QCOW_NAME,
            "path": str(source_qcow_path),
            "backing_file": SOURCE_BASE_NAME,
            "size": source_qcow_path.stat().st_size,
            "sha256": sha256_file(source_qcow_path),
            "mode": "0444",
        },
        "note": "Source disk = exactly one qcow2 layer over the RAW source chassis; all inputs read-only.",
    }
    config.SOURCE_MANIFEST.write_text(
        json.dumps(source_manifest, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os.chmod(config.SOURCE_MANIFEST, 0o444)

    return manifest
