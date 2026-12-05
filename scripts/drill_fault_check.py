#!/usr/bin/env python3
"""Failure-path verification for the two-round boot drill.

Builds two synthetic *faulty bootable products* (real x86 MBR sectors assembled
from scripts/fault_guests/*.asm, written into qcow2 product diffs over the
sample A RAW chassis), registers them in the running service's product
catalogue, and starts drills through the HTTP API:

  * ``fault-hang-*``      : guest prints a banner then halts, never writes the
                            marker and never powers off -> round 1 watchdog
                            timeout; the report must name the FIRST boot.
  * ``fault-writeonly-*`` : guest writes + confirms the marker and cleanly
                            shuts down on every boot but never reads it back
                            -> round 1 passes, round 2 misses the read-back
                            report; the report must name the SECOND boot.

This proves the web/API failure attribution required by the task
("超时或缺少预期标记时，网页指出失败的是哪次启动").

The script talks to a live server (default http://127.0.0.1:8000) and writes
the fault products into ``--data-dir`` (default /workspace/data) so the same
server sees them.  Standard library only for HTTP; it imports the repo's
``app`` package for image/catalogue helpers (run with the project venv or any
Python that can import app.config/app.store/app.qemu).

Exit code 0 = all assertions passed.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
FAULT_ASM_DIR = PROJECT_ROOT / "scripts" / "fault_guests"

PASS_COUNT = 0
FAIL_COUNT = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS_COUNT, FAIL_COUNT
    if condition:
        PASS_COUNT += 1
        print(f"  PASS  {name}" + (f"  [{detail}]" if detail else ""))
    else:
        FAIL_COUNT += 1
        print(f"  FAIL  {name}" + (f"  [{detail}]" if detail else ""))


def http_json(method: str, url: str, payload: dict | None = None, timeout: int = 300):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8"))
        except Exception:
            return exc.code, None


def find_nasm() -> str:
    return os.environ.get("NASM") or shutil.which("nasm") or "nasm"


def assemble(asm_path: Path, out_bin: Path) -> Path:
    proc = subprocess.run(
        [find_nasm(), "-f", "bin", str(asm_path), "-o", str(out_bin)],
        capture_output=True, text=True,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"nasm failed for {asm_path}:\n{proc.stderr}")
    data = out_bin.read_bytes()
    if len(data) != 512 or data[510:512] != b"\x55\xaa":
        raise RuntimeError(f"{out_bin} is not a valid 512-byte MBR")
    return out_bin


def register_fault_product(data_dir: Path, fault_id: str, label: str, sector_bin: Path) -> str:
    """Create artifacts/products/<fault_id>/diff.qcow2 with the fault MBR at
    LBA0 (shadowing chassis A's good sector) and add it to the catalogue."""
    os.environ["GSB_DATA_DIR"] = str(data_dir)
    sys.path.insert(0, str(PROJECT_ROOT))
    # Import after env is set so config resolves the right DATA_DIR.
    from app import config, store, qemu  # noqa: E402

    base = store.get_base("chassis-sample-a.raw")
    base_path = store.base_path_for("chassis-sample-a.raw")
    pdir = store.product_dir(fault_id)
    pdir.mkdir(parents=True, exist_ok=True)

    stage = Path(tempfile.mkdtemp(prefix="gsb-fault-stage-"))
    try:
        stage_base = stage / "chassis-sample-a.raw"
        shutil.copyfile(base_path, stage_base)
        os.chmod(stage_base, 0o444)
        diff = stage / "diff.qcow2"
        qemu.create_overlay(
            "diff.qcow2", "chassis-sample-a.raw",
            config.DISK_VIRTUAL_SIZE, config.CLUSTER_SIZE, stage,
            backing_format="raw",
        )
        # Overwrite LBA0 of the product diff with the fault boot sector.
        qemu.io_write_file(diff, sector_bin, 0, 512)
        target_diff = pdir / "diff.qcow2"
        shutil.copyfile(diff, target_diff)
    finally:
        shutil.rmtree(stage, ignore_errors=True)

    record = {
        "product_id": fault_id,
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "attempt_id": fault_id,
        "name": f"故障样例 · {label}",
        "status": "published",
        "base": base,
        "diff": {
            "filename": "diff.qcow2",
            "download_bytes": target_diff.stat().st_size,
            "allocated_disk_bytes": target_diff.stat().st_blocks * 512,
            "cluster_size": config.CLUSTER_SIZE,
            "block_size": config.BLOCK_SIZE,
            "changed_blocks": 1,
            "run_count": 1,
            "written_payload_bytes": 512,
        },
        "virtual_size": config.DISK_VIRTUAL_SIZE,
        "bootable": True,
        "guest_protocol": "gsb-drill-v1",
        "marker_lba": 61440,
        "marker_magic": "GSB-DRILL-MARKER-V1",
        "download_name": f"{fault_id}.qcow2",
        "download_url": f"/api/products/{fault_id}/download",
        "fault_injection": label,
    }
    store._atomic_write_json(pdir / "product.json", record)
    with store.PRODUCTS_LOCK:
        if config.PRODUCTS_INDEX.exists():
            try:
                index = store._read_json(config.PRODUCTS_INDEX)
            except Exception:
                index = {"products": []}
        else:
            index = {"products": []}
        products = [p for p in index.get("products", []) if p.get("product_id") != fault_id]
        products.append(record)
        store._atomic_write_json(config.PRODUCTS_INDEX, {"products": products})
    return fault_id


def wait_terminal(base_url: str, drill_id: str, deadline_s: int) -> dict:
    deadline = time.monotonic() + deadline_s
    report: dict = {}
    while time.monotonic() < deadline:
        status, report = http_json("GET", f"{base_url}/api/drills/{drill_id}")
        if status == 200 and report.get("status") in ("passed", "failed", "cancelled", "error"):
            return report
        time.sleep(1)
    raise TimeoutError(f"fault drill {drill_id} did not finish: {report.get('status')}")


def start_and_wait(base_url: str, product_id: str, timeout_s: int, wait_s: int) -> dict:
    status, started = http_json(
        "POST", f"{base_url}/api/drills",
        {"product_id": product_id, "round_timeout_seconds": timeout_s},
    )
    if status != 200 or not started:
        raise RuntimeError(f"start drill failed HTTP {status}: {started}")
    return wait_terminal(base_url, started["drill_id"], wait_s)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")
    data_dir = Path(args.data_dir)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    print(f"== Fault-path drill checks against {base_url} (data={data_dir}) ==")
    status, health = http_json("GET", f"{base_url}/api/health")
    check("server healthy with QEMU system emulator",
          status == 200 and health and health.get("qemu_system_available"), str(health)[:120] if health else "")

    build_dir = Path(tempfile.mkdtemp(prefix="gsb-fault-bin-"))
    hang_bin = assemble(FAULT_ASM_DIR / "hang.asm", build_dir / "hang.bin")
    wo_bin = assemble(FAULT_ASM_DIR / "writeonly.asm", build_dir / "writeonly.bin")
    check("fault guest sectors assembled (512 B + 55AA)", hang_bin.is_file() and wo_bin.is_file())

    hang_pid = f"fault-hang-{stamp}"
    wo_pid = f"fault-writeonly-{stamp}"
    print(f"-- registering {hang_pid} (hang) and {wo_pid} (write-only) --")
    register_fault_product(data_dir, hang_pid, "引导挂起·第1轮超时", hang_bin)
    register_fault_product(data_dir, wo_pid, "只写不读·第2轮缺标记", wo_bin)

    status, cat = http_json("GET", f"{base_url}/api/products")
    ids = {p["product_id"] for p in (cat or {}).get("products", [])}
    check("fault products visible in catalogue", hang_pid in ids and wo_pid in ids)

    # --- Fault 1: hang -> round 1 timeout, attributed to first boot -------------
    print("\n-- Fault 1: hang guest (expect failed at round 1 / timeout) --")
    r1 = start_and_wait(base_url, hang_pid, timeout_s=10, wait_s=90)
    rounds = r1.get("rounds", [])
    print("   status:", r1.get("status"), "failed_round:", r1.get("failed_round"),
          "kind:", r1.get("failure_kind"))
    print("   reason:", (r1.get("reason") or "")[:260].replace("\n", " | "))
    check("hang drill status=failed", r1.get("status") == "failed", r1.get("status"))
    check("failure attributed to round 1", r1.get("failed_round") == 1, str(r1.get("failed_round")))
    check("failure kind=timeout", r1.get("failure_kind") == "timeout", str(r1.get("failure_kind")))
    check("round 1 record status=timeout", bool(rounds) and rounds[0].get("status") == "timeout",
          str(rounds[0].get("status") if rounds else None))
    check("Chinese reason names the FIRST boot", "第 1 次启动" in (r1.get("reason") or ""))
    check("round 2 never started (pending)", len(rounds) == 2 and rounds[1].get("status") == "pending")
    ddir = data_dir / "drills" / r1["drill_id"]
    check("hang drill temporary disks cleaned",
          ddir.is_dir() and not [p for p in ddir.glob("*") if p.suffix in (".qcow2", ".raw")])

    # --- Fault 2: write-only -> round 1 passes, round 2 missing readback --------
    print("\n-- Fault 2: write-only guest (expect round 1 pass, round 2 fail) --")
    r2 = start_and_wait(base_url, wo_pid, timeout_s=30, wait_s=120)
    rounds = r2.get("rounds", [])
    print("   status:", r2.get("status"), "failed_round:", r2.get("failed_round"),
          "kind:", r2.get("failure_kind"))
    for rnd in rounds:
        print(f"   round {rnd['round']}: {rnd['status']} rc={rnd.get('qemu_returncode')} "
              f"serial={(rnd.get('serial_text') or '').strip()[:160]!r}")
    check("write-only drill status=failed", r2.get("status") == "failed", r2.get("status"))
    check("failure attributed to round 2", r2.get("failed_round") == 2, str(r2.get("failed_round")))
    check("failure kind=missing_marker", r2.get("failure_kind") == "missing_marker", str(r2.get("failure_kind")))
    check("round 1 passed with WRITE-CONFIRM",
          bool(rounds) and rounds[0].get("status") == "passed"
          and "GSB-WRITE-CONFIRM marker=GSB-DRILL-MARKER-V1" in (rounds[0].get("serial_text") or ""))
    check("round 2 failed and its serial lacks READBACK-OK",
          len(rounds) > 1 and rounds[1].get("status") == "failed"
          and "GSB-READBACK-OK" not in (rounds[1].get("serial_text") or "")
          and "GSB-WRITE-CONFIRM" in (rounds[1].get("serial_text") or ""))
    check("Chinese reason names the SECOND boot and read-back marker",
          "第 2 次启动" in (r2.get("reason") or "") and "READBACK" in (r2.get("reason") or ""))
    ddir2 = data_dir / "drills" / r2["drill_id"]
    check("write-only drill temporary disks cleaned",
          ddir2.is_dir() and not [p for p in ddir2.glob("*") if p.suffix in (".qcow2", ".raw")])

    shutil.rmtree(build_dir, ignore_errors=True)
    print(f"\n== FAULT E2E RESULT: {PASS_COUNT} passed, {FAIL_COUNT} failed ==")
    print(f"Fault products left in catalogue for UI inspection: {hang_pid}, {wo_pid}")
    return 1 if FAIL_COUNT else 0


if __name__ == "__main__":
    raise SystemExit(main())
