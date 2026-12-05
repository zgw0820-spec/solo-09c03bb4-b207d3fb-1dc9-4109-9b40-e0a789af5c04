#!/usr/bin/env python3
"""End-to-end verification for the GSB two-round QEMU boot drill.

Runs against a live server (default http://127.0.0.1:8000) using only the
Python standard library.  It exercises:

  * /api/health advertises the system emulator + boot guest
  * the page shell contains the drill workbench wiring
  * a fresh successful migration publishes a drillable product
  * POST /api/drills -> poll -> **passed** with round 1 WRITE-CONFIRM and
    round 2 READBACK-MARKER/READBACK-OK serial reports
  * the serial-log endpoint and the on-disk report/evidence
  * temporary drill disks (*.qcow2 / *.raw) are removed while logs remain
  * the selected RAW chassis and the published product diff are unchanged
    (originals read-only; only copies are used)
  * concurrent drills + a concurrent new-product publication all succeed
    (publishing is not blocked by running drills)
  * API validation (unknown product -> 404, short timeout -> 422,
    unknown drill -> 404)

Failure-round attribution (round 1 timeout / round 2 missing read-back) is
covered by scripts/drill_fault_check.py with synthetic fault guests.

Exit code 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"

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
            ctype = resp.headers.get("Content-Type", "")
            if "application/json" in ctype:
                return resp.status, json.loads(raw.decode("utf-8")), raw
            return resp.status, None, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, json.loads(raw.decode("utf-8")), raw
        except Exception:
            return exc.code, None, raw


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def wait_drill(base_url: str, drill_id: str, deadline_s: int = 240) -> dict:
    deadline = time.monotonic() + deadline_s
    report: dict = {}
    while time.monotonic() < deadline:
        _, report, _ = http_json("GET", f"{base_url}/api/drills/{drill_id}", timeout=30)
        if report and report.get("status") in ("passed", "failed", "cancelled", "error"):
            return report
        time.sleep(1)
    raise TimeoutError(f"drill {drill_id} did not finish in {deadline_s}s; last={report.get('status')}")


def run_drill(base_url: str, product_id: str, timeout_s: int = 60) -> dict:
    status, started, _ = http_json(
        "POST", f"{base_url}/api/drills",
        {"product_id": product_id, "round_timeout_seconds": timeout_s},
    )
    assert status == 200 and started, f"start drill failed: {status}"
    return wait_drill(base_url, started["drill_id"])


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    args = parser.parse_args()
    base_url = args.base_url.rstrip("/")
    data_dir = Path(args.data_dir)

    print(f"== Drill E2E against {base_url} (data={data_dir}) ==")

    # --- health -----------------------------------------------------------------
    status, health, _ = http_json("GET", f"{base_url}/api/health")
    check("GET /api/health 200", status == 200 and bool(health and health.get("ok")), str(health)[:140] if health else "")
    check("health reports qemu-system-x86_64 available",
          bool(health and health.get("qemu_system_available")),
          str(health.get("qemu_system_version") if health else None))
    check("health reports boot guest present", bool(health and health.get("boot_guest_ready")))
    check("health reports TCG/KVM accel", health and health.get("accel") in ("tcg", "kvm"), str(health and health.get("accel")))

    # --- page shell --------------------------------------------------------------
    status, _, html_raw = http_json("GET", f"{base_url}/")
    html = html_raw.decode("utf-8", errors="replace")
    check("page serves drill workbench markup",
          status == 200 and 'id="productList"' in html and 'id="drillPanel"' in html
          and "/api/drills" in html and "重启试机" in html)
    check("page explains two-round marker protocol",
          "GSB-WRITE-CONFIRM" in html and "GSB-READBACK-MARKER" in html
          and "第 1 次启动" in html and "第 2 次启动" in html)

    # --- product catalogue + fresh publication -----------------------------------
    status, products_resp, _ = http_json("GET", f"{base_url}/api/products")
    seed_products = (products_resp or {}).get("products", [])
    check("GET /api/products returns catalogue", status == 200 and isinstance(seed_products, list))
    check("at least one published sample product (seeded)", len(seed_products) >= 1, f"n={len(seed_products)}")

    status, migration, _ = http_json(
        "POST", f"{base_url}/api/migrations",
        {"base_filename": "chassis-sample-a.raw", "limit_bytes": 64 * 1024 * 1024},
        timeout=300,
    )
    check("fresh A/64MiB migration succeeds and publishes",
          status == 200 and migration and migration.get("status") == "success",
          (migration.get("reason") or "")[:160] if isinstance(migration, dict) else f"http={status}")
    new_pid = migration["attempt_id"] if migration else None
    status, products_resp, _ = http_json("GET", f"{base_url}/api/products")
    product_ids = {p["product_id"]: p for p in (products_resp or {}).get("products", [])}
    check("new product appears in catalogue with drill protocol",
          new_pid in product_ids and product_ids[new_pid].get("bootable") is True
          and product_ids[new_pid].get("guest_protocol") == "gsb-drill-v1",
          new_pid or "")

    chassis_a = data_dir / "bases" / "chassis-sample-a.raw"
    chassis_before = sha256_file(chassis_a) if chassis_a.is_file() else None
    product_diff = data_dir / "artifacts" / "products" / new_pid / "diff.qcow2" if new_pid else None
    diff_before = sha256_file(product_diff) if product_diff and product_diff.is_file() else None
    check("selected RAW chassis + product diff exist for immutability check",
          chassis_before is not None and diff_before is not None,
          f"chassis={chassis_a.exists()} diff={product_diff.exists() if product_diff else False}")

    # --- happy-path two-round drill ---------------------------------------------
    print("\n-- Happy path: two-round drill on freshly published A product --")
    report = run_drill(base_url, new_pid, timeout_s=90)
    did = report["drill_id"]
    check("drill reaches status=passed", report.get("status") == "passed",
          f"status={report.get('status')} round={report.get('failed_round')} reason={(report.get('reason') or '')[:200]}")
    check("no failed round recorded", report.get("failed_round") is None and report.get("failure_kind") is None)
    rounds = report.get("rounds", [])
    check("two round records present", len(rounds) == 2)
    r1, r2 = (rounds + [{}, {}])[:2]
    check("round 1 (write) passed", r1.get("status") == "passed", f"status={r1.get('status')} detail={r1.get('detail')}")
    check("round 1 serial has WRITE-CONFIRM + canonical marker",
          "GSB-WRITE-CONFIRM marker=GSB-DRILL-MARKER-V1" in (r1.get("serial_text") or ""),
          (r1.get("serial_text") or "")[:200].replace("\n", " | "))
    check("round 1 QEMU exited cleanly (rc=0)", r1.get("qemu_returncode") == 0, f"rc={r1.get('qemu_returncode')}")
    check("round 2 (read) passed", r2.get("status") == "passed", f"status={r2.get('status')} detail={r2.get('detail')}")
    check("round 2 serial reports READBACK-MARKER + READBACK-OK",
          "GSB-READBACK-MARKER marker=GSB-DRILL-MARKER-V1" in (r2.get("serial_text") or "")
          and "GSB-READBACK-OK" in (r2.get("serial_text") or "")
          and "phase=read" in (r2.get("serial_text") or ""),
          (r2.get("serial_text") or "")[:240].replace("\n", " | "))
    check("round 2 QEMU exited cleanly (rc=0)", r2.get("qemu_returncode") == 0, f"rc={r2.get('qemu_returncode')}")
    check("both rounds used the same drill disk name",
          report.get("chain", {}).get("drill_disk") == "drill-disk.qcow2"
          and report.get("chain", {}).get("drill_disk_backing_format") == "qcow2")
    check("chain references the selected chassis",
          report.get("chain", {}).get("base_raw") == "chassis-sample-a.raw"
          and report.get("chain", {}).get("product_diff_backing") == "chassis-sample-a.raw")

    # serial endpoint
    status, _serial_json, serial_raw = http_json("GET", f"{base_url}/api/drills/{did}/serial/2")
    check("serial log endpoint serves round-2 text",
          status == 200 and serial_raw and b"GSB-READBACK-OK" in serial_raw, f"http={status}")
    status, _, _ = http_json("GET", f"{base_url}/api/drills/{did}/serial/3")
    check("serial endpoint rejects round 3", status == 400, f"http={status}")

    # cleanup + evidence on disk
    ddir = data_dir / "drills" / did
    check("drill directory + report.json kept", (ddir / "report.json").is_file())
    leftover_disks = [p.name for p in ddir.glob("*") if p.suffix in (".qcow2", ".raw")] if ddir.is_dir() else ["<no dir>"]
    check("temporary drill disks cleaned after run", leftover_disks == [], f"leftover={leftover_disks}")
    for log_name in ("round1-serial.log", "round2-serial.log", "round1-qemu.log", "round2-qemu.log"):
        check(f"evidence kept: {log_name}", (ddir / log_name).is_file())
    check("report records cleanup removal list",
          bool(report.get("cleanup", {}).get("disk_files_removed")), str(report.get("cleanup"))[:200])

    # originals untouched
    if chassis_before and chassis_a.is_file():
        check("RAW chassis unchanged after drill (read-only original)",
              sha256_file(chassis_a) == chassis_before)
    if diff_before and product_diff and product_diff.is_file():
        check("published product diff unchanged after drill (read-only original)",
              sha256_file(product_diff) == diff_before)

    # --- API validation ----------------------------------------------------------
    status, bad, _ = http_json("POST", f"{base_url}/api/drills", {"product_id": "no-such-product", "round_timeout_seconds": 30})
    check("drill for unknown product -> 404", status == 404, str(bad)[:100])
    status, bad, _ = http_json("POST", f"{base_url}/api/drills", {"product_id": new_pid, "round_timeout_seconds": 1})
    check("round timeout below minimum -> 422", status == 422, f"http={status}")
    status, _, _ = http_json("GET", f"{base_url}/api/drills/no-such-drill")
    check("unknown drill report -> 404", status == 404, f"http={status}")

    # --- concurrency: drills + publishing at the same time -----------------------
    print("\n-- Concurrency: 2 drills + 1 new B publication in parallel --")
    seed_pid = seed_products[0]["product_id"] if seed_products else new_pid
    results: dict[str, object] = {}

    def drill_worker(key: str, pid: str) -> None:
        try:
            results[key] = run_drill(base_url, pid, timeout_s=90)
        except Exception as exc:  # noqa: BLE001
            results[key] = {"status": "worker_error", "error": str(exc)}

    def publish_worker() -> None:
        status, m, _ = http_json(
            "POST", f"{base_url}/api/migrations",
            {"base_filename": "chassis-sample-b.raw", "limit_bytes": 100 * 1024 * 1024},
            timeout=300,
        )
        results["publish_status"] = status
        results["publish"] = m

    t1 = threading.Thread(target=drill_worker, args=("drill_a", new_pid))
    t2 = threading.Thread(target=drill_worker, args=("drill_seed", seed_pid))
    t3 = threading.Thread(target=publish_worker)
    t1.start(); t2.start(); t3.start()
    t1.join(timeout=300); t2.join(timeout=300); t3.join(timeout=300)

    da = results.get("drill_a") or {}
    ds = results.get("drill_seed") or {}
    check("concurrent drill A passed", isinstance(da, dict) and da.get("status") == "passed",
          str(da.get("status") if isinstance(da, dict) else da))
    check("concurrent drill seed passed", isinstance(ds, dict) and ds.get("status") == "passed",
          str(ds.get("status") if isinstance(ds, dict) else ds))
    pub = results.get("publish") or {}
    check("new B product published while drills running",
          results.get("publish_status") == 200 and pub.get("status") == "success",
          (pub.get("reason") or "")[:160] if isinstance(pub, dict) else str(results.get("publish_status")))
    if isinstance(pub, dict) and pub.get("attempt_id"):
        status, cat, _ = http_json("GET", f"{base_url}/api/products")
        ids = {p["product_id"] for p in (cat or {}).get("products", [])}
        check("concurrently published B product is in catalogue", pub["attempt_id"] in ids)

    # history lists the drills
    status, drills_resp, _ = http_json("GET", f"{base_url}/api/drills")
    drill_ids = {d["drill_id"] for d in (drills_resp or {}).get("drills", [])}
    check("GET /api/drills history contains the happy-path drill", did in drill_ids)

    print(f"\n== DRILL E2E RESULT: {PASS_COUNT} passed, {FAIL_COUNT} failed ==")
    return 1 if FAIL_COUNT else 0


if __name__ == "__main__":
    raise SystemExit(main())
