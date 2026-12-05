"""Two-round QEMU x86 boot drill orchestrator.

For one published sample product (a verified qcow2 differential plus its RAW
chassis catalogue entry) a drill works as follows, entirely in background
threads so that migration/publishing requests keep working concurrently:

1. Create ``data/drills/<drill-id>/`` and materialise a *temporary* chain::

       drill-disk.qcow2  (fresh writable overlay = "演练盘", booted twice)
           └─ diff.qcow2          (copy of the selected published product)
                └─ <base>.raw     (copy of the selected read-only RAW chassis)

   The published product directory and ``data/bases`` originals are only ever
   read/copied; the copies in the drill dir are mode 0444 backing files and
   the top overlay is the only disk QEMU writes to.
2. Round 1 — boot ``drill-disk.qcow2`` with COM1 captured to a log.  The
   boot-sector guest finds no marker, writes the protocol marker at LBA 61440,
   prints ``GSB-WRITE-CONFIRM ...`` and powers off via QEMU's graceful 0x604
   shutdown port (QEMU exits 0 after flushing the qcow2 chain).
   Wait for the QEMU process to exit (watchdog timeout kills it).
3. Round 2 — boot the *same* ``drill-disk.qcow2`` again.  The guest reads the
   persisted marker and prints ``GSB-READBACK-MARKER ...`` /
   ``GSB-READBACK-OK``.  The drill passes only when this round's serial report
   matches.
4. Any timeout / missing / wrong marker records ``failed_round`` (1 or 2)
   and a Chinese reason naming the failing boot.
5. Always delete the temporary disk images (``*.qcow2`` / ``*.raw`` in the
   drill directory); ``report.json`` and serial/QEMU logs are kept as evidence.
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from . import config, guest_protocol, qemu, store

log = logging.getLogger("gsb.drill")


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def detect_accel() -> str:
    """Choose KVM when a usable /dev/kvm exists, otherwise TCG emulation."""
    mode = config.QEMU_ACCEL
    if mode in ("kvm", "tcg"):
        return mode
    return "kvm" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"


def build_qemu_argv(
    drill_id: str,
    round_no: int,
    disk_name: str,
    serial_log_name: str,
    accel: str,
) -> list[str]:
    """Build the deterministic QEMU command line for one boot round."""
    argv = [
        config.QEMU_SYSTEM,
        "-name", f"gsb-drill-{drill_id[:24]}-r{round_no}",
        "-accel", accel,
        "-machine", "pc",
        "-m", "256",
        "-smp", "1",
        # The drill guest only needs the IDE disk + COM1; no network devices
        # (avoids the e1000 option-ROM dependency and keeps the run isolated).
        "-nic", "none",
        "-drive", f"file={disk_name},format=qcow2,if=ide",
        "-boot", "order=c,menu=off",
        "-serial", f"file:{serial_log_name}",
        "-display", "none",
        # The guest reset/reboot must terminate this QEMU process instead of
        # silently restarting; each round is a separate QEMU invocation.
        "-no-reboot",
        # The boot sector powers off via QEMU's graceful 0x604 shutdown port,
        # which makes QEMU close/flush the qcow2 chain before exiting 0.
        # No isa-debug-exit device: its abrupt exit() would skip the block
        # flush and could lose the round-1 marker in the top overlay.
    ]
    if config.QEMU_BIOS_DIR:
        argv += ["-L", config.QEMU_BIOS_DIR]
    return argv


def _round_skeleton(round_no: int, phase: str, title: str) -> dict[str, Any]:
    return {
        "round": round_no,
        "phase": phase,
        "title": title,
        "status": "pending",  # pending | running | passed | failed | timeout | cancelled
        "started_at": None,
        "finished_at": None,
        "duration_ms": None,
        "qemu_returncode": None,
        "qemu_argv": None,
        "accel": None,
        "serial_log": f"round{round_no}-serial.log",
        "qemu_log": f"round{round_no}-qemu.log",
        "serial_text": "",
        "serial_tail": "",
        "qemu_log_tail": "",
        "expected_tokens": [],
        "found_tokens": [],
        "marker_observed": None,
        "detail": None,
    }


def _tail(text: str, limit: int = 4000) -> str:
    if not text:
        return ""
    return text[-limit:]


def cleanup_disk_files(ddir: Path) -> list[str]:
    """Delete every temporary disk image inside a drill directory.

    Text evidence (report.json, *.log) is preserved.  Read-only copies are
    made writable first so unlink works regardless of umask/ownership.
    """
    removed: list[str] = []
    for pattern in ("*.qcow2", "*.raw"):
        for path in ddir.glob(pattern):
            try:
                try:
                    os.chmod(path, 0o644)
                except OSError:
                    pass
                path.unlink()
                removed.append(path.name)
            except OSError:
                log.exception("failed to remove temporary drill disk %s", path)
    return sorted(removed)


class DrillRunner:
    """In-process registry of running drills plus persisted reports."""

    def __init__(self) -> None:
        self._reports: dict[str, dict[str, Any]] = {}
        self._cancel_events: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    # -- public API ---------------------------------------------------------

    def start(self, product: dict[str, Any], timeout_seconds: int) -> dict[str, Any]:
        drill_id = (
            datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
        )
        base = product.get("base", {})
        report: dict[str, Any] = {
            "drill_id": drill_id,
            "created_at": _now(),
            "finished_at": None,
            "status": "queued",  # queued | running | passed | failed | cancelled | error
            "failed_round": None,
            "failure_kind": None,  # timeout | missing_marker | bad_marker | qemu_error | setup_error | cancelled | interrupted
            "reason": None,
            "product_id": product["product_id"],
            "product_name": product.get("name", product["product_id"]),
            "base": {
                "filename": base.get("filename"),
                "label": base.get("label", base.get("filename")),
                "sha256": base.get("sha256"),
                "size": base.get("size"),
            },
            "chain": {
                "drill_disk": "drill-disk.qcow2",
                "product_diff": "diff.qcow2",
                "base_raw": base.get("filename"),
                "virtual_size": product.get("virtual_size", config.DISK_VIRTUAL_SIZE),
                "originals_read_only": True,
            },
            "protocol": guest_protocol.PROTOCOL_VERSION,
            "marker": {
                "lba": guest_protocol.MARKER_LBA,
                "byte_offset": guest_protocol.MARKER_BYTE_OFFSET,
                "magic": guest_protocol.MARKER_MAGIC,
            },
            "round_timeout_seconds": timeout_seconds,
            "accel": detect_accel(),
            "qemu_system": config.QEMU_SYSTEM,
            "qemu_system_version": qemu.qemu_system_version(),
            "rounds": [
                _round_skeleton(1, "write", "第 1 次启动 · 来宾写入试机标记并经串口确认后关机"),
                _round_skeleton(2, "read", "第 2 次启动 · 同一张演练盘读回标记并经串口报告"),
            ],
            "cleanup": None,
        }
        with self._lock:
            self._reports[drill_id] = report
            self._cancel_events[drill_id] = threading.Event()
        store.save_drill_report(report)

        thread = threading.Thread(
            target=self._run_thread,
            args=(drill_id, product, timeout_seconds),
            name=f"drill-{drill_id}",
            daemon=True,
        )
        thread.start()
        log.info("drill %s started for product %s (timeout=%ss)", drill_id, product["product_id"], timeout_seconds)
        return self.get(drill_id)  # type: ignore[return-value]

    def get(self, drill_id: str) -> dict[str, Any] | None:
        import copy

        with self._lock:
            report = self._reports.get(drill_id)
        if report is not None:
            # Deep copy: the runner thread keeps mutating this dict while the
            # FastAPI response encoder iterates it on another thread.
            return copy.deepcopy(report)
        return store.load_drill_report(drill_id)

    def list_recent(self, limit: int = 50) -> list[dict[str, Any]]:
        return store.list_drill_reports(limit)

    def cancel(self, drill_id: str) -> dict[str, Any] | None:
        event = self._cancel_events.get(drill_id)
        if event is not None:
            event.set()
        report = self.get(drill_id)
        if report is not None and report.get("status") in ("queued", "running"):
            report["status"] = "cancelling"
            store.save_drill_report(report)
        return report

    def recover_interrupted(self) -> int:
        """Mark drills left running by a service restart as interrupted and
        remove any orphaned temporary disks."""
        recovered = 0
        for report in store.list_drill_reports(limit=200):
            drill_id = report["drill_id"]
            ddir = store.drill_dir(drill_id)
            removed = cleanup_disk_files(ddir) if ddir.is_dir() else []
            if report.get("status") in ("queued", "running", "cancelling"):
                report["status"] = "error"
                report["failed_round"] = report.get("failed_round") or 1
                report["failure_kind"] = "interrupted"
                report["reason"] = (
                    "服务在演练进行期间重启，该演练被中断；临时演练盘已清理，"
                    "请重新发起一次两轮试机。"
                )
                report["finished_at"] = _now()
                report["cleanup"] = {"disk_files_removed": removed, "cleaned_at": _now()}
                store.save_drill_report(report)
                recovered += 1
            elif report.get("cleanup") is None and removed:
                report["cleanup"] = {"disk_files_removed": removed, "cleaned_at": _now()}
                store.save_drill_report(report)
        if recovered:
            log.warning("recovered %s interrupted drill(s) from previous process", recovered)
        return recovered

    # -- background execution ----------------------------------------------

    def _persist(self, report: dict[str, Any]) -> None:
        try:
            store.save_drill_report(report)
        except Exception:  # noqa: BLE001 - persistence is best-effort
            log.exception("failed to persist drill report %s", report.get("drill_id"))

    def _run_thread(self, drill_id: str, product: dict[str, Any], timeout_seconds: int) -> None:
        report = self._reports[drill_id]
        cancel_event = self._cancel_events.get(drill_id) or threading.Event()
        ddir = store.drill_dir(drill_id)
        ddir.mkdir(parents=True, exist_ok=True)
        terminal_status = "error"
        try:
            report["status"] = "running"
            self._persist(report)

            # ---- preflight: emulator + guest + catalogue chain -------------
            if not qemu.qemu_system_available():
                raise RuntimeError(
                    f"未找到可用的 x86 系统模拟器（{config.QEMU_SYSTEM}）："
                    "Docker 镜像需安装 qemu-system-x86（Debian 包 qemu-system-x86）。"
                )
            if not config.BOOT_SECTOR_BIN.is_file() or not guest_protocol.guest_binary_has_protocol(
                config.BOOT_SECTOR_BIN
            ):
                raise RuntimeError(
                    f"试机引导扇区缺失或协议标记不全：{config.BOOT_SECTOR_BIN}；"
                    "请先运行 python scripts/build_guest.py。"
                )
            base_filename = product["base"]["filename"]
            base_path = store.base_path_for(base_filename)
            product_diff = store.product_diff_path(product["product_id"])

            # ---- materialise the temporary drill chain ---------------------
            chain = self._prepare_chain(ddir, product, base_filename, base_path, product_diff)
            report["chain"].update(chain)
            self._persist(report)

            # ---- Round 1: write --------------------------------------------
            r1 = self._run_round(report, ddir, 1, timeout_seconds, cancel_event)
            if r1["status"] != "passed":
                terminal_status = self._fail_round(report, 1, r1)
                return

            # ---- Round 2: read back the SAME drill disk --------------------
            r2 = self._run_round(report, ddir, 2, timeout_seconds, cancel_event)
            if r2["status"] != "passed":
                terminal_status = self._fail_round(report, 2, r2)
                return

            # ---- success ----------------------------------------------------
            report["status"] = "passed"
            report["failed_round"] = None
            report["failure_kind"] = None
            magic = guest_protocol.MARKER_MAGIC
            report["reason"] = (
                f"两轮启动全部通过：第 1 次启动来宾在演练盘 LBA {guest_protocol.MARKER_LBA} "
                f"写入标记 {magic} 并经串口确认（GSB-WRITE-CONFIRM）后正常关机，QEMU 进程已退出；"
                f"第 2 次启动使用同一张演练盘，来宾经串口报告读回标记 "
                f"GSB-READBACK-MARKER marker={magic} 与 GSB-READBACK-OK，"
                "证明差分盘 + RAW 底盘链上的系统盘重启后内容保持、可以启动。"
            )
            report["marker"]["verified_by_round"] = 2
            terminal_status = "passed"
            log.info("drill %s PASSED product=%s", drill_id, product["product_id"])

        except _DrillCancelled:
            report["status"] = "cancelled"
            report["failure_kind"] = "cancelled"
            report["reason"] = "演练被操作员取消，QEMU 进程已终止；临时盘将清理。"
            terminal_status = "cancelled"
            log.info("drill %s cancelled", drill_id)
        except Exception as exc:  # noqa: BLE001 - any failure becomes a report
            log.exception("drill %s failed with setup/runtime error", drill_id)
            report["status"] = "error"
            report["failure_kind"] = "setup_error"
            report["reason"] = f"演练未能开始或发生编排异常：{type(exc).__name__}: {exc}"
            report["failed_round"] = report.get("failed_round")
            terminal_status = "error"
        finally:
            removed = cleanup_disk_files(ddir)
            report["cleanup"] = {
                "disk_files_removed": removed,
                "cleaned_at": _now(),
                "kept_evidence": [
                    "report.json",
                    "round1-serial.log", "round1-qemu.log",
                    "round2-serial.log", "round2-qemu.log",
                ],
            }
            report["finished_at"] = _now()
            report["status"] = report.get("status") if report.get("status") in (
                "passed", "failed", "cancelled", "error"
            ) else terminal_status
            self._persist(report)
            self._cancel_events.pop(drill_id, None)

    def _prepare_chain(
        self,
        ddir: Path,
        product: dict[str, Any],
        base_filename: str,
        base_path: Path,
        product_diff: Path,
    ) -> dict[str, Any]:
        """Copy the selected product diff + RAW chassis into the drill dir and
        create the writable top drill overlay."""
        # Product differential as ``diff.qcow2`` (its internal backing is the
        # bare chassis file name, resolved inside this directory).
        chain_diff = ddir / "diff.qcow2"
        shutil.copyfile(product_diff, chain_diff)
        os.chmod(chain_diff, 0o444)

        # The selected RAW chassis, under its catalogue file name, read-only.
        chain_base = ddir / base_filename
        shutil.copyfile(base_path, chain_base)
        os.chmod(chain_base, 0o444)

        # The temporary drill disk = fresh qcow2 overlay on the product diff
        # (the product diff is itself qcow2, so the backing format must be
        # qcow2; create_overlay's default "raw" is only correct for a RAW
        # chassis backing).  Recording the wrong backing format makes QEMU
        # interpret the qcow2 diff as raw and the guest never boots.
        drill_disk = ddir / "drill-disk.qcow2"
        size = int(product.get("virtual_size", config.DISK_VIRTUAL_SIZE))
        qemu.create_overlay(
            "drill-disk.qcow2",
            "diff.qcow2",
            size,
            config.CLUSTER_SIZE,
            ddir,
            backing_format="qcow2",
        )
        info = qemu.image_info_json(drill_disk)
        diff_info = qemu.image_info_json(chain_diff)

        # Preflight: materialise the chain once and confirm LBA 0 carries a
        # valid MBR boot signature.  A mis-linked/non-bootable chain would
        # otherwise make SeaBIOS fail silently and the round only time out;
        # fail fast here with an actionable setup error.
        probe_raw = ddir / "boot-probe.raw"
        chain_boot_token = False
        try:
            qemu.convert_to_raw(drill_disk, probe_raw, src_format="qcow2")
            with open(probe_raw, "rb") as fh:
                sector0 = fh.read(512)
            if len(sector0) != 512 or sector0[510:512] != b"\x55\xaa":
                raise RuntimeError(
                    "所选成品链展开后 LBA 0 没有 x86 引导签名 0xAA55，"
                    "该成品不可启动，无法进行重启试机。"
                )
            chain_boot_token = guest_protocol.TOKEN_BANNER.encode() in sector0
        finally:
            probe_raw.unlink(missing_ok=True)

        return {
            "drill_disk_backing": info.get("backing-filename"),
            "drill_disk_backing_format": info.get("backing-filename-format"),
            "product_diff_backing": diff_info.get("backing-filename"),
            "product_diff_format": diff_info.get("format"),
            "boot_sector_signature_ok": True,
            "boot_guest_token_in_sector0": chain_boot_token,
            "product_diff_sha256": _sha256(product_diff),
            "base_sha256": _sha256(chain_base),
        }

    def _run_round(
        self,
        report: dict[str, Any],
        ddir: Path,
        round_no: int,
        timeout_seconds: int,
        cancel_event: threading.Event,
    ) -> dict[str, Any]:
        rnd = report["rounds"][round_no - 1]
        rnd["status"] = "running"
        rnd["started_at"] = _now()
        rnd["accel"] = report.get("accel")
        rnd["expected_tokens"] = (
            [guest_protocol.TOKEN_WRITE_CONFIRM, f"marker={guest_protocol.MARKER_MAGIC}"]
            if round_no == 1
            else [
                guest_protocol.TOKEN_READBACK_MARKER,
                f"marker={guest_protocol.MARKER_MAGIC}",
                guest_protocol.TOKEN_READBACK_OK,
            ]
        )
        self._persist(report)

        serial_path = ddir / f"round{round_no}-serial.log"
        qemu_log_path = ddir / f"round{round_no}-qemu.log"
        for stale in (serial_path, qemu_log_path):
            stale.unlink(missing_ok=True)

        argv = build_qemu_argv(
            report["drill_id"],
            round_no,
            "drill-disk.qcow2",
            serial_path.name,
            report.get("accel") or detect_accel(),
        )
        rnd["qemu_argv"] = argv
        self._persist(report)

        started = time.monotonic()
        timed_out = False
        cancelled = False
        rc: int | None = None
        try:
            with open(qemu_log_path, "wb") as err_fh:
                proc = subprocess.Popen(
                    argv,
                    cwd=str(ddir),
                    stdin=subprocess.DEVNULL,
                    stdout=err_fh,
                    stderr=subprocess.STDOUT,
                )
                deadline = started + timeout_seconds
                while True:
                    try:
                        rc = proc.wait(timeout=0.25)
                        break
                    except subprocess.TimeoutExpired:
                        if cancel_event.is_set():
                            cancelled = True
                            proc.terminate()
                            try:
                                rc = proc.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                proc.kill()
                                rc = proc.wait()
                            break
                        if time.monotonic() >= deadline:
                            timed_out = True
                            log.warning(
                                "drill %s round %s timeout after %ss; killing qemu pid=%s",
                                report["drill_id"], round_no, timeout_seconds, proc.pid,
                            )
                            proc.kill()
                            rc = proc.wait()
                            break
        except FileNotFoundError as exc:
            rnd["status"] = "failed"
            rnd["detail"] = f"无法启动 QEMU 可执行文件：{exc}"
            rnd["finished_at"] = _now()
            rnd["duration_ms"] = int((time.monotonic() - started) * 1000)
            self._persist(report)
            raise RuntimeError(rnd["detail"]) from exc

        duration_ms = int((time.monotonic() - started) * 1000)
        rnd["finished_at"] = _now()
        rnd["duration_ms"] = duration_ms
        rnd["qemu_returncode"] = rc

        serial_text = ""
        if serial_path.is_file():
            serial_text = serial_path.read_text(encoding="utf-8", errors="replace")
        qemu_log_text = ""
        if qemu_log_path.is_file():
            qemu_log_text = qemu_log_path.read_text(encoding="utf-8", errors="replace")
        rnd["serial_text"] = serial_text
        rnd["serial_tail"] = _tail(serial_text)
        rnd["qemu_log_tail"] = _tail(qemu_log_text, 2000)

        parsed = guest_protocol.parse_serial(round_no, serial_text)
        rnd["found_tokens"] = parsed.found_tokens
        rnd["marker_observed"] = (
            parsed.write_reported_marker if round_no == 1 else parsed.readback_marker
        )
        if parsed.guest_error:
            rnd["detail"] = f"来宾串口报错：{parsed.guest_error}"

        if cancelled:
            rnd["status"] = "cancelled"
            self._persist(report)
            raise _DrillCancelled()

        if timed_out:
            rnd["status"] = "timeout"
            if round_no == 1 and parsed.write_round_ok:
                rnd["detail"] = (
                    "来宾已打印写入确认，但 QEMU 在超时前未退出（关机流程未生效），"
                    "看门狗已终止进程。"
                )
            elif round_no == 2 and parsed.read_round_ok:
                rnd["detail"] = (
                    "来宾已打印读回成功，但 QEMU 在超时前未退出（关机流程未生效），"
                    "看门狗已终止进程。"
                )
            else:
                rnd["detail"] = f"QEMU 运行超过 {timeout_seconds}s 仍未完成本轮协议并退出，已被终止。"
            self._persist(report)
            return rnd

        # Process exited on its own (guest power-off or a QEMU error).
        if round_no == 1:
            if parsed.write_round_ok:
                rnd["status"] = "passed"
            else:
                rnd["status"] = "failed"
                if parsed.write_confirmed and parsed.write_reported_marker != guest_protocol.MARKER_MAGIC:
                    rnd["detail"] = f"写入确认中的标记不匹配：{parsed.write_reported_marker!r}"
                elif parsed.guest_error:
                    rnd["detail"] = parsed.guest_error
                elif rc not in (0, 33):
                    rnd["detail"] = f"QEMU 异常退出（returncode={rc}）且无写入确认；见 QEMU 日志。"
                else:
                    rnd["detail"] = "串口缺少 GSB-WRITE-CONFIRM 写入确认标记。"
        else:
            if parsed.read_round_ok:
                rnd["status"] = "passed"
            else:
                rnd["status"] = "failed"
                if parsed.readback_marker and parsed.readback_marker != guest_protocol.MARKER_MAGIC:
                    rnd["detail"] = f"读回标记不匹配：{parsed.readback_marker!r}"
                elif parsed.guest_error:
                    rnd["detail"] = parsed.guest_error
                elif rc not in (0, 33):
                    rnd["detail"] = f"QEMU 异常退出（returncode={rc}）且无读回报告；见 QEMU 日志。"
                else:
                    rnd["detail"] = "串口缺少 GSB-READBACK-MARKER / GSB-READBACK-OK 读回标记。"

        self._persist(report)
        log.info(
            "drill %s round %s -> %s (%s ms, rc=%s)",
            report["drill_id"], round_no, rnd["status"], duration_ms, rc,
        )
        return rnd

    def _fail_round(self, report: dict[str, Any], round_no: int, rnd: dict[str, Any]) -> str:
        """Mark the whole drill failed and build the explicit Chinese reason."""
        report["status"] = "failed"
        report["failed_round"] = round_no
        timeout_like = rnd["status"] == "timeout"
        if timeout_like:
            report["failure_kind"] = "timeout"
        elif "不匹配" in (rnd.get("detail") or ""):
            report["failure_kind"] = "bad_marker"
        else:
            report["failure_kind"] = "missing_marker"

        round_label = "第 1 次启动（写入轮）" if round_no == 1 else "第 2 次启动（读回轮）"
        if timeout_like:
            what = (
                f"在 {report['round_timeout_seconds']} 秒超时内未完成协议并关机，"
                "QEMU 已被看门狗终止"
            )
        else:
            what = (rnd.get("detail") or "缺少预期的串口标记").rstrip("。")
        tail = (rnd.get("serial_tail") or "").strip()
        qemu_tail = (rnd.get("qemu_log_tail") or "").strip()
        reason = (
            f"❌ 失败发生在{round_label}：{what}。"
        )
        if round_no == 1:
            reason += (
                "首轮要求来宾把试机标记 "
                f"{guest_protocol.MARKER_MAGIC} 写入演练盘 LBA {guest_protocol.MARKER_LBA}，"
                "经串口输出 GSB-WRITE-CONFIRM 确认并等待 QEMU 进程退出；"
                "该轮未满足，因此不会进行第二次启动。"
            )
        else:
            reason += (
                "第二次启动要求同一张演练盘上的标记被读回，并经串口报告 "
                f"GSB-READBACK-MARKER marker={guest_protocol.MARKER_MAGIC} 与 GSB-READBACK-OK；"
                "该轮未收到相符报告，说明重启后磁盘上的试机标记/系统内容未能保持。"
            )
        if tail:
            reason += f"\n本轮串口输出摘录：\n{tail[-800:]}"
        if qemu_tail and rnd.get("qemu_returncode") not in (0, 33, None):
            reason += f"\nQEMU 日志摘录：\n{qemu_tail[-600:]}"
        report["reason"] = reason
        self._persist(report)
        log.warning("drill %s FAILED at round %s (%s)", report["drill_id"], round_no, report["failure_kind"])
        return "failed"


class _DrillCancelled(Exception):
    """Internal control flow for operator cancellation."""


def _sha256(path: Path) -> str:
    from .utils import sha256_file

    return sha256_file(path)


# Module-level singleton used by the FastAPI routes.
runner = DrillRunner()
