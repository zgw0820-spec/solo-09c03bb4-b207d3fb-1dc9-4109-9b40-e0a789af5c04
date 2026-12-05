#!/usr/bin/env python3
"""End-to-end verification for the GSB differential migration service.

Runs against a live server (default http://127.0.0.1:8000) using only the
Python standard library.  It exercises:

  * /api/health and /api/bases metadata (two distinct RAW chassis + SHA-256)
  * the full A-success -> A-cap-rejection -> B-cap-rejection -> B-success
    -> A-small-cap-success state machine and the "last good stays downloadable"
    requirement
  * the downloaded artifact independently: bytes are saved into a fresh
    receiver directory together with the selected chassis and converted back
    with qemu-img; the resulting RAW SHA-256 must equal the source chain RAW
  * the explicit zeroed-block requirement at offset 48 MiB
  * input validation (unknown base / bad limit)
  * the HTML page serving both base file names

Exit code 0 = all checks passed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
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


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def qemu_img() -> str:
    return os.environ.get("QEMU_IMG") or shutil.which("qemu-img") or "qemu-img"


def independent_readback(downloaded_qcow2: Path, base_path: Path, work: Path) -> tuple[bool, str, str]:
    """Simulate the receiver: place diff + chosen chassis in one dir and read."""
    recv = work / "receiver"
    recv.mkdir(parents=True, exist_ok=True)
    diff_dst = recv / "diff.qcow2"
    shutil.copyfile(downloaded_qcow2, diff_dst)
    shutil.copyfile(base_path, recv / base_path.name)
    readback = recv / "readback.raw"
    proc = subprocess.run(
        [qemu_img(), "convert", "-f", "qcow2", "-O", "raw", str(diff_dst), str(readback)],
        capture_output=True, text=True, cwd=str(recv), timeout=900,
    )
    if proc.returncode != 0:
        return False, "", "qemu-img convert failed: " + proc.stderr[-500:]
    return True, sha256_file(readback), str(readback)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    args = parser.parse_args()

    base_url = args.base_url.rstrip("/")
    data_dir = Path(args.data_dir)
    bases_dir = data_dir / "bases"

    print(f"== E2E against {base_url} (data={data_dir}, qemu-img={qemu_img()}) ==")

    # --- health -----------------------------------------------------------------
    status, health, _ = http_json("GET", f"{base_url}/api/health")
    check("GET /api/health 200", status == 200 and health and health.get("ok"), str(health)[:160] if health else "")
    print(f"    qemu: {health.get('qemu_version') if health else '?'}")

    # --- page --------------------------------------------------------------------
    status, _, html_raw = http_json("GET", f"{base_url}/")
    html = html_raw.decode("utf-8", errors="replace")
    check("GET / serves HTML", status == 200 and "差分盘迁移" in html)
    # Base cards are rendered client-side from /api/state; assert the shell and
    # the dynamic data wiring are present (the two filenames are asserted via
    # /api/state above).
    check("page has base selector + state wiring",
          'id="baseList"' in html and "/api/state" in html
          and "选择接收端的样例 RAW 底盘" in html)
    check("page has SHA-256 and byte-limit controls", "SHA-256" in html and "limitBytes" in html)

    # --- bases catalogue ---------------------------------------------------------
    status, state, _ = http_json("GET", f"{base_url}/api/state")
    check("GET /api/state 200", status == 200)
    bases = state.get("bases", []) if state else []
    check("two selectable RAW bases", len(bases) == 2, f"got {len(bases)}")
    by_name = {b["filename"]: b for b in bases}
    for name in ("chassis-sample-a.raw", "chassis-sample-b.raw"):
        b = by_name.get(name)
        check(f"base metadata {name}", bool(b and len(b.get("sha256", "")) == 64 and b.get("size") == 64 * 1024 * 1024),
              (b or {}).get("sha256", "")[:24])
    alpha_sha = by_name["chassis-sample-a.raw"]["sha256"]
    source_base_sha = sha256_file(data_dir / "source" / "source-base.raw")
    check("sample A is byte-identical to source RAW chassis", alpha_sha == source_base_sha,
          f"a={alpha_sha[:16]} src={source_base_sha[:16]}")
    check("sample B differs from source RAW chassis",
          by_name["chassis-sample-b.raw"]["sha256"] != source_base_sha)

    # --- invalid input -----------------------------------------------------------
    status, bad, _ = http_json("POST", f"{base_url}/api/migrations",
                               {"base_filename": "does-not-exist.raw", "limit_bytes": 1048576})
    check("unknown base -> HTTP 400", status == 400, str(bad)[:120])
    status, bad, _ = http_json("POST", f"{base_url}/api/migrations",
                               {"base_filename": "chassis-sample-a.raw", "limit_bytes": 0})
    check("limit 0 -> HTTP 422", status == 422, f"status={status}")

    # --- Attempt 1: A with generous cap -> success ------------------------------
    print("\n-- Attempt 1: base A, limit 64 MiB (expect success, small diff) --")
    status, m1, _ = http_json("POST", f"{base_url}/api/migrations",
                              {"base_filename": "chassis-sample-a.raw", "limit_bytes": 64 * 1024 * 1024})
    check("A/64MiB HTTP 200", status == 200, f"status={status}")
    check("A/64MiB status=success", m1 and m1.get("status") == "success", m1.get("reason") if m1 else "")
    if m1:
        d1 = m1["diff"]
        check("A diff readback hash matches source", m1["verify"]["hash_match"] is True
              and m1["verify"]["qemu_compare_ok"] is True)
        check("A diff is small (< 4 MiB)", d1["download_bytes"] < 4 * 1024 * 1024,
              f"download_bytes={d1['download_bytes']} blocks={d1['changed_blocks']} runs={d1['run_count']}")
        check("A diff within 64 MiB cap", d1["download_bytes"] <= 64 * 1024 * 1024)
        check("A backing is exactly sample A", m1["verify"]["backing_filename"] == "chassis-sample-a.raw"
              and m1["verify"]["chain_ok"] is True)
        a1_id = m1["attempt_id"]
        a1_source_sha = m1["verify"]["source_raw_sha256"]
        a1_recv_readback = data_dir / "receive" / a1_id / "readback.raw"
        check("A receive readback file exists", a1_recv_readback.exists())

        # zeroed-block requirement: 48 MiB block must be all zero in readback
        with open(a1_recv_readback, "rb") as fh:
            fh.seek(48 * 1024 * 1024)
            zero_block = fh.read(64 * 1024)
        check("zeroed 48MiB block preserved as zeros in readback", zero_block == b"\x00" * (64 * 1024))
        with open(bases_dir / "chassis-sample-a.raw", "rb") as fh:
            fh.seek(48 * 1024 * 1024)
            base_block = fh.read(64 * 1024)
        check("A chassis 48MiB block was non-zero (meaningful zeroing test)",
              base_block != b"\x00" * (64 * 1024) and b"SRC-ZERO-TARGET" in base_block)

    # --- Attempt 2: A with absurdly small cap -> rejected_limit, last stays A1 ---
    print("\n-- Attempt 2: base A, limit 1 byte (expect rejected_limit; last unchanged) --")
    status, m2, _ = http_json("POST", f"{base_url}/api/migrations",
                              {"base_filename": "chassis-sample-a.raw", "limit_bytes": 1})
    check("A/1B status=rejected_limit", m2 and m2.get("status") == "rejected_limit", m2.get("reason", "")[:120] if m2 else "")
    check("A/1B readback still verified", m2 and m2["verify"]["hash_match"] is True)
    check("rejection reason explains cap", m2 and "超过" in (m2.get("reason") or "") and "上限" in (m2.get("reason") or ""))
    status, last, _ = http_json("GET", f"{base_url}/api/artifact/last")
    check("last artifact still attempt 1 (A)", status == 200 and last["attempt_id"] == a1_id,
          f"last={last.get('attempt_id') if last else None}")
    status, dl, dl_raw = http_json("GET", f"{base_url}/download/last")
    check("download/last still serves A1", status == 200 and len(dl_raw) == last["diff"]["download_bytes"]
          and sha256_bytes(dl_raw) == sha256_file(data_dir / "artifacts" / "last" / "diff.qcow2"),
          f"http={status} bytes={len(dl_raw)} expected={last['diff']['download_bytes']}")

    # --- Attempt 3: B with 5 MiB cap -> rejected_limit -------------------------
    print("\n-- Attempt 3: base B, limit 5 MiB (expect rejected_limit, last stays A) --")
    status, m3, _ = http_json("POST", f"{base_url}/api/migrations",
                              {"base_filename": "chassis-sample-b.raw", "limit_bytes": 5 * 1024 * 1024})
    check("B/5MiB status=rejected_limit", m3 and m3.get("status") == "rejected_limit",
          (m3.get("reason") or "")[:160] if m3 else "")
    if m3:
        check("B diff is genuinely large (> 5 MiB)", m3["diff"]["download_bytes"] > 5 * 1024 * 1024,
              f"download_bytes={m3['diff']['download_bytes']} blocks={m3['diff']['changed_blocks']}")
        check("B readback matches source", m3["verify"]["hash_match"] is True)
        check("B backing is sample B", m3["verify"]["backing_filename"] == "chassis-sample-b.raw")
    status, last, _ = http_json("GET", f"{base_url}/api/artifact/last")
    check("last artifact remains A1 after B rejection", last and last["attempt_id"] == a1_id
          and last["base"]["filename"] == "chassis-sample-a.raw")
    # independent re-verification of the still-served A download
    with tempfile.TemporaryDirectory(prefix="e2e-dl-a-") as tmp:
        dl_path = Path(tmp) / "downloaded-a.qcow2"
        dl_path.write_bytes(dl_raw)
        ok, rb_sha, rb_path = independent_readback(dl_path, bases_dir / "chassis-sample-a.raw", Path(tmp))
        check("downloaded A artifact independently read back with only chassis A",
              ok and rb_sha == a1_source_sha, f"rb={rb_sha[:16] if rb_sha else '?'} src={a1_source_sha[:16]}")

    # --- Attempt 4: B with 100 MiB cap -> success, last switches to B -----------
    print("\n-- Attempt 4: base B, limit 100 MiB (expect success; last switches to B) --")
    status, m4, _ = http_json("POST", f"{base_url}/api/migrations",
                              {"base_filename": "chassis-sample-b.raw", "limit_bytes": 100 * 1024 * 1024})
    check("B/100MiB status=success", m4 and m4.get("status") == "success", m4.get("reason") if m4 else "")
    b_id = m4["attempt_id"] if m4 else None
    b_source_sha = m4["verify"]["source_raw_sha256"] if m4 else None
    if m4:
        check("B diff within 100 MiB", m4["diff"]["download_bytes"] <= 100 * 1024 * 1024)
        check("B changed blocks far more than A", m4["diff"]["changed_blocks"] > 20,
              f"blocks={m4['diff']['changed_blocks']}")
    status, last, _ = http_json("GET", f"{base_url}/api/artifact/last")
    check("last artifact switched to B", last and last["attempt_id"] == b_id
          and last["base"]["filename"] == "chassis-sample-b.raw",
          f"last={last.get('attempt_id') if last else None}")
    status, dl_b, dl_b_raw = http_json("GET", f"{base_url}/download/last")
    check("download/last now serves B", status == 200 and len(dl_b_raw) == last["diff"]["download_bytes"])
    with tempfile.TemporaryDirectory(prefix="e2e-dl-b-") as tmp:
        dl_path = Path(tmp) / "downloaded-b.qcow2"
        dl_path.write_bytes(dl_b_raw)
        ok, rb_sha, _ = independent_readback(dl_path, bases_dir / "chassis-sample-b.raw", Path(tmp))
        check("downloaded B artifact independently read back with only chassis B",
              ok and rb_sha == b_source_sha, f"rb={rb_sha[:16] if rb_sha else '?'} src={b_source_sha[:16] if b_source_sha else '?'}")

    # --- Attempt 5: A with 2 MiB -> success, leaves last = A (nice demo state) --
    print("\n-- Attempt 5: base A, limit 2 MiB (expect success; final last = A) --")
    status, m5, _ = http_json("POST", f"{base_url}/api/migrations",
                              {"base_filename": "chassis-sample-a.raw", "limit_bytes": 2 * 1024 * 1024})
    check("A/2MiB status=success", m5 and m5.get("status") == "success",
          (m5.get("reason") or "")[:160] if m5 else "")
    if m5:
        check("A diff fits 2 MiB", m5["diff"]["download_bytes"] <= 2 * 1024 * 1024,
              f"bytes={m5['diff']['download_bytes']}")
    status, last, _ = http_json("GET", f"{base_url}/api/artifact/last")
    check("final last artifact is A again", last and last["base"]["filename"] == "chassis-sample-a.raw")

    # --- history -----------------------------------------------------------------
    status, state, _ = http_json("GET", f"{base_url}/api/state")
    attempts = state.get("attempts", []) if state else []
    statuses = [a.get("status") for a in attempts]
    check("history records all 5 attempts", len(attempts) >= 5, f"n={len(attempts)}")
    check("history contains both rejection outcomes",
          "rejected_limit" in statuses and statuses.count("success") >= 3, str(statuses))

    print(f"\n== RESULT: {PASS_COUNT} passed, {FAIL_COUNT} failed ==")
    return 1 if FAIL_COUNT else 0


if __name__ == "__main__":
    raise SystemExit(main())
