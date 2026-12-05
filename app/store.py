"""Persistence helpers: base catalogue, last-success artifact, product
catalogue, drill reports and attempt history.

State is plain JSON files under ``DATA_DIR`` so it survives container
restarts via the mounted volume and is easy to inspect.
"""
from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any

from . import config
from .utils import sha256_file

PRODUCTS_LOCK = threading.Lock()
DRILLS_LOCK = threading.Lock()


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".staging")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os_replace(tmp, path)


def load_base_manifest() -> dict[str, Any] | None:
    if config.BASE_MANIFEST.exists():
        try:
            return json.loads(config.BASE_MANIFEST.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None
    return None


def list_bases() -> list[dict[str, Any]]:
    """Return the selectable receiver RAW chassis catalogue."""
    manifest = load_base_manifest()
    if manifest and manifest.get("bases"):
        return list(manifest["bases"])

    # Fallback: scan the bases directory (e.g. manifest removed).
    bases: list[dict[str, Any]] = []
    if config.BASES_DIR.exists():
        for path in sorted(config.BASES_DIR.glob("*.raw")):
            bases.append(
                {
                    "filename": path.name,
                    "label": path.name,
                    "description": "扫描发现的 RAW 底盘（缺少 manifest 元数据）。",
                    "variant": "unknown",
                    "recommended": "false",
                    "size": path.stat().st_size,
                    "size_mib": round(path.stat().st_size / (1024 * 1024), 2),
                    "sha256": sha256_file(path),
                }
            )
    return bases


def get_base(filename: str) -> dict[str, Any]:
    """Look up a base by its catalogue file name. Raises KeyError."""
    for base in list_bases():
        if base["filename"] == filename:
            return base
    raise KeyError(filename)


def base_path_for(filename: str) -> Path:
    """Resolve a catalogue base name inside ``BASES_DIR`` (no path traversal)."""
    name = Path(filename).name
    if name != filename or not name.endswith(".raw"):
        raise ValueError(f"非法底盘文件名: {filename!r}")
    path = (config.BASES_DIR / name).resolve()
    bases_root = config.BASES_DIR.resolve()
    if path.parent != bases_root or not path.is_file():
        raise FileNotFoundError(f"底盘不存在: {name}")
    return path


def load_last_artifact() -> dict[str, Any] | None:
    """Metadata of the last successful, still-downloadable product."""
    if not config.LAST_ARTIFACT_JSON.exists():
        return None
    try:
        artifact = json.loads(config.LAST_ARTIFACT_JSON.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if not config.LAST_DIFF_QCOW2.exists():
        return None
    # Always report the real on-disk download size of the served file.
    artifact.setdefault("diff", {})["download_bytes"] = config.LAST_DIFF_QCOW2.stat().st_size
    return artifact


def list_attempts(limit: int = 30) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if config.JOBS_DIR.exists():
        for meta_path in config.JOBS_DIR.glob("*/meta.json"):
            try:
                items.append(json.loads(meta_path.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                continue
    items.sort(key=lambda m: str(m.get("created_at", "")), reverse=True)
    return items[:limit]


def save_attempt(meta: dict[str, Any]) -> None:
    attempt_dir = config.JOBS_DIR / meta["attempt_id"]
    attempt_dir.mkdir(parents=True, exist_ok=True)
    (attempt_dir / "meta.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    with config.ATTEMPTS_LOG.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(meta, ensure_ascii=False) + "\n")


def publish_last_artifact(artifact: dict[str, Any], diff_path: Path) -> None:
    """Atomically promote a verified diff into ``artifacts/last``."""
    config.ARTIFACT_DIR.mkdir(parents=True, exist_ok=True)
    tmp_diff = config.ARTIFACT_DIR / "diff.qcow2.staging"
    with open(diff_path, "rb") as src, open(tmp_diff, "wb") as dst:
        while True:
            chunk = src.read(1 << 20)
            if not chunk:
                break
            dst.write(chunk)
    os_replace(tmp_diff, config.LAST_DIFF_QCOW2)

    tmp_json = config.ARTIFACT_DIR / "artifact.json.staging"
    tmp_json.write_text(
        json.dumps(artifact, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    os_replace(tmp_json, config.LAST_ARTIFACT_JSON)


def os_replace(src: Path, dst: Path) -> None:
    import os

    os.replace(src, dst)


# ---------------------------------------------------------------------------
# Published sample products (one per successful migration)
# ---------------------------------------------------------------------------

def _product_summary(record: dict[str, Any]) -> dict[str, Any]:
    """Public catalogue view of a product record."""
    return {
        "product_id": record["product_id"],
        "created_at": record.get("created_at"),
        "attempt_id": record.get("attempt_id"),
        "name": record.get("name", record["product_id"]),
        "base": record.get("base", {}),
        "diff": record.get("diff", {}),
        "virtual_size": record.get("virtual_size", config.DISK_VIRTUAL_SIZE),
        "bootable": record.get("bootable", True),
        "guest_protocol": record.get("guest_protocol"),
        "marker_magic": record.get("marker_magic"),
        "download_url": f"/api/products/{record['product_id']}/download",
        "drill_url": f"/api/drills",
    }


def load_products_index() -> list[dict[str, Any]]:
    """Return the product catalogue summaries, newest first."""
    if not config.PRODUCTS_INDEX.exists():
        return []
    try:
        data = _read_json(config.PRODUCTS_INDEX)
    except (json.JSONDecodeError, OSError):
        return []
    items = data.get("products", []) if isinstance(data, dict) else data
    summaries = [_product_summary(p) for p in items if isinstance(p, dict) and p.get("product_id")]
    summaries.sort(key=lambda p: str(p.get("created_at", "")), reverse=True)
    return summaries


def list_products() -> list[dict[str, Any]]:
    return load_products_index()


def product_dir(product_id: str) -> Path:
    """Resolve a product id inside ``artifacts/products`` (no traversal)."""
    if not product_id or not all(c.isalnum() or c in "-_" for c in product_id) or len(product_id) > 120:
        raise ValueError(f"非法成品编号: {product_id!r}")
    path = (config.PRODUCTS_DIR / product_id).resolve()
    root = config.PRODUCTS_DIR.resolve()
    if path.parent != root:
        raise ValueError(f"非法成品编号: {product_id!r}")
    return path


def get_product(product_id: str) -> dict[str, Any]:
    """Load the full ``product.json`` record. Raises KeyError."""
    pdir = product_dir(product_id)
    meta_path = pdir / "product.json"
    if not meta_path.is_file():
        # Fall back to the index summary so callers still get a clear error.
        for summary in load_products_index():
            if summary["product_id"] == product_id:
                raise KeyError(product_id)
        raise KeyError(product_id)
    return _read_json(meta_path)


def product_diff_path(product_id: str) -> Path:
    path = product_dir(product_id) / "diff.qcow2"
    if not path.is_file():
        raise FileNotFoundError(f"成品差分盘缺失: {product_id}")
    return path


def publish_product(artifact: dict[str, Any], diff_path: Path) -> dict[str, Any]:
    """Copy a verified migration diff into a stable product directory and
    add/update its entry in the products catalogue.

    The product id equals the migration attempt id, so every successful
    generation becomes a selectable, drillable published sample while the
    legacy ``artifacts/last`` pointer keeps serving ``/download/last``.
    """
    from . import guest_protocol

    product_id = artifact["attempt_id"]
    pdir = product_dir(product_id)
    pdir.mkdir(parents=True, exist_ok=True)

    target_diff = pdir / "diff.qcow2"
    tmp_diff = pdir / "diff.qcow2.staging"
    with open(diff_path, "rb") as src, open(tmp_diff, "wb") as dst:
        while True:
            chunk = src.read(1 << 20)
            if not chunk:
                break
            dst.write(chunk)
    os_replace(tmp_diff, target_diff)

    base = artifact.get("base", {})
    product = {
        "product_id": product_id,
        "created_at": artifact.get("created_at"),
        "attempt_id": artifact.get("attempt_id"),
        "name": f"可启动样例成品 · {base.get('label', base.get('filename', product_id))}",
        "status": "published",
        "base": base,
        "diff": artifact.get("diff", {}),
        "verify": artifact.get("verify", {}),
        "limit_check": artifact.get("limit_check", {}),
        "virtual_size": artifact.get("source", {}).get(
            "virtual_size", config.DISK_VIRTUAL_SIZE
        ),
        "bootable": True,
        "guest_protocol": guest_protocol.PROTOCOL_VERSION,
        "marker_lba": guest_protocol.MARKER_LBA,
        "marker_magic": guest_protocol.MARKER_MAGIC,
        "download_name": artifact.get(
            "download_name", f"migration-diff-{Path(base.get('filename', 'x.raw')).stem}.qcow2"
        ),
        "download_url": f"/api/products/{product_id}/download",
    }
    _atomic_write_json(pdir / "product.json", product)

    with PRODUCTS_LOCK:
        config.PRODUCTS_DIR.mkdir(parents=True, exist_ok=True)
        try:
            index = _read_json(config.PRODUCTS_INDEX) if config.PRODUCTS_INDEX.exists() else {"products": []}
        except (json.JSONDecodeError, OSError):
            index = {"products": []}
        products = [p for p in index.get("products", []) if p.get("product_id") != product_id]
        products.append(product)
        _atomic_write_json(config.PRODUCTS_INDEX, {"products": products})

    return _product_summary(product)


def import_last_as_product(artifact: dict[str, Any]) -> dict[str, Any] | None:
    """Adopt an existing ``artifacts/last`` artifact as a catalogue product
    (used when upgrading a data directory created before the product catalogue
    existed).  Returns the new summary or None when the diff is missing."""
    if not config.LAST_DIFF_QCOW2.exists():
        return None
    return publish_product(artifact, config.LAST_DIFF_QCOW2)


# ---------------------------------------------------------------------------
# Drill reports
# ---------------------------------------------------------------------------

def drill_dir(drill_id: str) -> Path:
    if not drill_id or not all(c.isalnum() or c in "-_" for c in drill_id) or len(drill_id) > 120:
        raise ValueError(f"非法演练编号: {drill_id!r}")
    path = (config.DRILLS_DIR / drill_id).resolve()
    root = config.DRILLS_DIR.resolve()
    if path.parent != root:
        raise ValueError(f"非法演练编号: {drill_id!r}")
    return path


def save_drill_report(report: dict[str, Any]) -> None:
    """Atomically persist a drill report and append the JSONL audit line."""
    ddir = drill_dir(report["drill_id"])
    ddir.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(ddir / "report.json", report)
    with DRILLS_LOCK:
        config.STATE_DIR.mkdir(parents=True, exist_ok=True)
        with config.DRILLS_LOG.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(report, ensure_ascii=False) + "\n")


def load_drill_report(drill_id: str) -> dict[str, Any] | None:
    path = drill_dir(drill_id) / "report.json"
    if not path.is_file():
        return None
    try:
        return _read_json(path)
    except (json.JSONDecodeError, OSError):
        return None


def list_drill_reports(limit: int = 50) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    if config.DRILLS_DIR.exists():
        for report_path in config.DRILLS_DIR.glob("*/report.json"):
            try:
                items.append(json.loads(report_path.read_text(encoding="utf-8")))
            except (json.JSONDecodeError, OSError):
                continue
    items.sort(key=lambda r: str(r.get("created_at", "")), reverse=True)
    return items[:limit]
