"""Persistence helpers: base catalogue, last-success artifact, attempt history.

State is plain JSON files under ``DATA_DIR`` so it survives container
restarts via the mounted volume and is easy to inspect.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from . import config
from .utils import sha256_file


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
