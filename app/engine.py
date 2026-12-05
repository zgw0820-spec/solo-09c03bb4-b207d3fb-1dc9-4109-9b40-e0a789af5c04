"""Differential qcow2 migration engine.

Pipeline for one attempt
------------------------
1. Read the source qcow2 chain (one qcow2 layer + its RAW source chassis) and
   materialise the *visible* source disk as a working RAW file with
   ``qemu-img convert``.  Input images are never modified.
2. Create a fresh per-attempt **receiving directory** containing the selected
   receiver sample RAW chassis under its catalogue file name.
3. Create the migration differential as a qcow2 overlay whose backing file is
   that chassis (bare relative name, ``cluster_size=64KiB``, virtual size =
   the source disk size).
4. Compare the materialised source RAW against the selected chassis in
   64 KiB cluster-aligned blocks.  For every contiguous run of differing
   blocks, extract the exact source bytes and write them into the overlay with
   ``qemu-io write -s <payload>`` at the matching offset.  Blocks that are
   identical stay unallocated in the overlay and are served by the chassis.
   Because whole source blocks are copied (including all-zero blocks), the
   reconstructed content is byte-identical even when the source top layer
   explicitly zeroed blocks.
5. In the receiving directory, convert the new qcow2 back to RAW using *only*
   the selected chassis chain, and verify SHA-256 equality with the
   materialised source plus ``qemu-img compare`` and a backing-name check.
6. Measure the qcow2 file's real size (the HTTP download byte count).  Only
   when read-back matches **and** the size is within the user limit is the
   artifact promoted to ``artifacts/last`` (the new download).  Otherwise the
   previous last-good artifact and its chassis metadata are left untouched and
   a Chinese reason is returned.
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config, qemu, store
from .utils import sha256_file

log = logging.getLogger("gsb.engine")

# Serialise generation: each attempt owns its directory, but the "last good"
# pointer and the QEMU subprocesses are simpler and safer under one lock.
MIGRATION_LOCK = threading.Lock()


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def compute_diff_runs(
    source_raw: Path,
    base_raw: Path,
    virtual_size: int,
    block_size: int,
) -> list[tuple[int, int]]:
    """Return cluster-aligned ``(offset, length)`` runs where source differs.

    The base is read as a RAW image; bytes past its EOF behave as zeroes,
    matching QEMU's RAW backing behaviour.
    """
    runs: list[tuple[int, int]] = []
    run_start: int | None = None
    run_length = 0

    with open(source_raw, "rb") as src_fh, open(base_raw, "rb") as base_fh:
        offset = 0
        while offset < virtual_size:
            src_block = src_fh.read(block_size)
            if not src_block:
                break
            base_block = base_fh.read(len(src_block))
            if len(base_block) < len(src_block):
                base_block = base_block + b"\x00" * (len(src_block) - len(base_block))

            if src_block != base_block:
                if run_start is None:
                    run_start = offset
                    run_length = len(src_block)
                else:
                    run_length += len(src_block)
            elif run_start is not None:
                runs.append((run_start, run_length))
                run_start = None
                run_length = 0

            offset += len(src_block)

        if run_start is not None:
            runs.append((run_start, run_length))

    return runs


def _extract_run(source_raw: Path, offset: int, length: int, destination: Path) -> None:
    with open(source_raw, "rb") as src_fh, open(destination, "wb") as dst_fh:
        src_fh.seek(offset)
        remaining = length
        while remaining > 0:
            chunk = src_fh.read(min(1 << 20, remaining))
            if not chunk:
                raise IOError(f"short read extracting run at {offset}")
            dst_fh.write(chunk)
            remaining -= len(chunk)


def _promote(diff_path: Path, meta: dict[str, Any]) -> None:
    base = meta["base"]
    artifact = {
        "attempt_id": meta["attempt_id"],
        "created_at": meta["created_at"],
        "status": "success",
        "base": {
            "filename": base["filename"],
            "label": base.get("label", base["filename"]),
            "sha256": base["sha256"],
            "size": base["size"],
        },
        "source_raw_sha256": meta["source"]["raw_sha256"],
        "diff": meta["diff"],
        "verify": {
            "readback_sha256": meta["verify"]["readback_sha256"],
            "match": meta["verify"]["hash_match"],
            "qemu_compare_ok": meta["verify"]["qemu_compare_ok"],
            "backing_filename": meta["verify"]["backing_filename"],
            "chain_ok": meta["verify"]["chain_ok"],
        },
        "limit_check": meta["limit_check"],
        "download_url": "/download/last",
        "download_name": f"migration-diff-{Path(base['filename']).stem}.qcow2",
    }
    store.publish_last_artifact(artifact, diff_path)
    # Every verified success also becomes a stable, selectable published
    # sample product that the two-round QEMU boot drill can target.
    try:
        store.publish_product(artifact, diff_path)
    except Exception:  # noqa: BLE001 - catalogue failure must not undo publish
        log.exception("failed to register product catalogue entry for %s", meta["attempt_id"])


def run_migration(base_filename: str, limit_bytes: int) -> dict[str, Any]:
    """Execute one migration attempt. See module docstring."""
    with MIGRATION_LOCK:
        return _run_locked(base_filename, limit_bytes)


def _run_locked(base_filename: str, limit_bytes: int) -> dict[str, Any]:
    base_meta = store.get_base(base_filename)  # KeyError -> route maps to 400
    base_path = store.base_path_for(base_filename)

    attempt_id = (
        datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    )
    created_at = _now()
    started = time.monotonic()

    job_dir = config.JOBS_DIR / attempt_id
    work_dir = job_dir / "work"
    receive_dir = config.RECEIVE_DIR / attempt_id
    work_dir.mkdir(parents=True, exist_ok=True)
    receive_dir.mkdir(parents=True, exist_ok=True)

    meta: dict[str, Any] = {
        "attempt_id": attempt_id,
        "created_at": created_at,
        "base": {
            "filename": base_meta["filename"],
            "label": base_meta.get("label", base_meta["filename"]),
            "description": base_meta.get("description", ""),
            "variant": base_meta.get("variant", ""),
            "size": base_meta["size"],
            "sha256": base_meta["sha256"],
        },
        "limit_bytes": limit_bytes,
        "status": "running",
        "reason": None,
    }

    try:
        # ---- 1. Materialise the visible source disk (read-only inputs) ----
        source_info = qemu.image_info_json(config.SOURCE_DISK_QCOW2)
        virtual_size = int(source_info["virtual-size"])
        source_backing = source_info.get("backing-filename", config.SOURCE_BASE_RAW.name)

        source_full = work_dir / "source.full.raw"
        qemu.convert_to_raw(
            config.SOURCE_DISK_QCOW2, source_full, src_format="qcow2"
        )
        source_sha = sha256_file(source_full)

        # ---- 2. Build the simulated receiver directory ---------------------
        # The receiver already owns the selected chassis; place a read-only
        # copy under its catalogue file name so the chain is self-contained.
        recv_base = receive_dir / base_filename
        if not recv_base.exists():
            shutil.copyfile(base_path, recv_base)
            recv_base.chmod(0o444)

        # ---- 3. Create the QEMU differential qcow2 over that chassis ------
        diff_name = "diff.qcow2"
        diff_path = receive_dir / diff_name
        qemu.create_overlay(
            diff_name,
            base_filename,
            virtual_size,
            config.CLUSTER_SIZE,
            receive_dir,
        )

        # ---- 4. Compute and write the block differences -------------------
        runs = compute_diff_runs(
            source_full, recv_base, virtual_size, config.BLOCK_SIZE
        )
        written_bytes = sum(length for _, length in runs)
        changed_blocks = written_bytes // config.BLOCK_SIZE

        for index, (offset, length) in enumerate(runs):
            payload = work_dir / f"run-{index:04d}.bin"
            _extract_run(source_full, offset, length, payload)
            qemu.io_write_file(diff_path, payload, offset, length)
            payload.unlink(missing_ok=True)

        # ---- 5. Read back using only the selected chassis -----------------
        readback_path = receive_dir / "readback.raw"
        qemu.convert_to_raw(diff_path, readback_path, src_format="qcow2")
        readback_sha = sha256_file(readback_path)
        readback_size = readback_path.stat().st_size
        hash_match = readback_sha == source_sha and readback_size == virtual_size

        compare_rc, compare_output = qemu.compare_images(source_full, readback_path)
        qemu_compare_ok = compare_rc == 0

        diff_info = qemu.image_info_json(diff_path)
        backing_name = diff_info.get("backing-filename", "") or ""
        # The overlay must reference exactly the selected chassis by basename,
        # resolved inside this receive directory.
        chain_ok = (
            Path(backing_name).name == base_filename
            and not Path(backing_name).is_absolute()
            and (receive_dir / backing_name).is_file()
        )

        # ---- 6. Measure the actual download and apply the byte cap ---------
        diff_bytes = diff_path.stat().st_size
        allocated_bytes = diff_path.stat().st_blocks * 512
        under_limit = diff_bytes <= limit_bytes
        elapsed = round(time.monotonic() - started, 2)

        verify = {
            "source_disk": config.SOURCE_DISK_QCOW2.name,
            "source_backing": source_backing,
            "source_raw_sha256": source_sha,
            "readback_sha256": readback_sha,
            "readback_size": readback_size,
            "hash_match": hash_match,
            "qemu_compare_ok": qemu_compare_ok,
            "qemu_compare_output": compare_output.strip()[-600:],
            "backing_filename": backing_name,
            "chain_ok": chain_ok,
        }
        diff_info_out = {
            "filename": diff_name,
            "download_bytes": diff_bytes,
            "allocated_disk_bytes": allocated_bytes,
            "cluster_size": config.CLUSTER_SIZE,
            "block_size": config.BLOCK_SIZE,
            "changed_blocks": changed_blocks,
            "run_count": len(runs),
            "written_payload_bytes": written_bytes,
        }
        limit_check = {
            "limit_bytes": limit_bytes,
            "download_bytes": diff_bytes,
            "under_limit": under_limit,
            "headroom_bytes": limit_bytes - diff_bytes,
        }

        meta.update(
            source={
                "qcow2": config.SOURCE_DISK_QCOW2.name,
                "raw_base": config.SOURCE_BASE_RAW.name,
                "virtual_size": virtual_size,
                "raw_sha256": source_sha,
            },
            diff=diff_info_out,
            verify=verify,
            limit_check=limit_check,
            elapsed_seconds=elapsed,
        )

        # ---- 7. Verdict + promotion ----------------------------------------
        if hash_match and qemu_compare_ok and chain_ok and under_limit:
            meta["status"] = "success"
            meta["reason"] = None
            meta["download_url"] = "/download/last"
            _promote(diff_path, meta)
            log.info(
                "attempt %s SUCCESS base=%s diff=%s bytes blocks=%s",
                attempt_id,
                base_filename,
                diff_bytes,
                changed_blocks,
            )
        elif hash_match and qemu_compare_ok and chain_ok and not under_limit:
            meta["status"] = "rejected_limit"
            meta["reason"] = (
                f"回读校验已通过（差分盘 + 选定底盘重建结果与源盘逐字节一致），"
                f"但差分盘实际下载大小为 {diff_bytes:,} 字节（约 {diff_bytes / 1048576:.2f} MiB），"
                f"超过填写的传输上限 {limit_bytes:,} 字节（约 {limit_bytes / 1048576:.2f} MiB），"
                f"超出 {diff_bytes - limit_bytes:,} 字节。本次不发布新下载；"
                f"上次回读相符且未超限的成品及其底盘说明仍可在页面下方下载。"
                f"可改选与源盘同源的「样例底盘 A」，或调高字节上限后重试「样例底盘 B」。"
            )
            meta["download_url"] = None
            log.info(
                "attempt %s REJECTED-LIMIT base=%s diff=%s limit=%s",
                attempt_id,
                base_filename,
                diff_bytes,
                limit_bytes,
            )
        else:
            problems = []
            if not (hash_match and qemu_compare_ok):
                problems.append(
                    f"回读内容与源盘不一致（源 RAW SHA-256 {source_sha[:16]}… / "
                    f"回读 SHA-256 {readback_sha[:16]}…）"
                )
            if not chain_ok:
                problems.append(
                    f"回读链未只引用选定底盘（backing={backing_name!r}, 期望 {base_filename!r}）"
                )
            meta["status"] = "rejected_verify"
            meta["reason"] = (
                "回读校验未通过，已拒绝发布新下载：" + "；".join(problems) + "。"
                "上次成功成品仍保留可用。"
            )
            meta["download_url"] = None
            log.warning("attempt %s REJECTED-VERIFY: %s", attempt_id, problems)

        store.save_attempt(meta)
        return meta

    except Exception as exc:
        log.exception("migration attempt %s failed", attempt_id)
        meta["status"] = "error"
        meta["reason"] = f"生成过程发生异常：{type(exc).__name__}: {exc}"
        meta["elapsed_seconds"] = round(time.monotonic() - started, 2)
        try:
            store.save_attempt(meta)
        except Exception:  # pragma: no cover - best effort
            log.exception("failed to persist error attempt meta")
        raise
