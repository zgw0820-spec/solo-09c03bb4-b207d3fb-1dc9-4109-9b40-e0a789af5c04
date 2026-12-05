"""FastAPI application for the QEMU differential-disk migration workbench."""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel, Field

from . import config, engine, qemu, store

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("gsb.web")

WEB_INDEX = Path(__file__).resolve().parent / "web" / "index.html"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.ensure_dirs()
    # Generate the deterministic sample image set on first boot.
    # In Docker this runs inside the container with qemu-img installed.
    try:
        from .fixtures import ensure_fixtures

        manifest = ensure_fixtures()
        log.info(
            "fixtures ready: %s | qemu=%s",
            [b["filename"] for b in manifest.get("bases", [])],
            manifest.get("qemu_version"),
        )
    except Exception:
        log.exception("fixture initialisation failed; API will still start")
    yield


app = FastAPI(
    title="异地机房差分盘迁移工作台",
    description=(
        "选择接收端样例 RAW 底盘与传输字节上限，使用 QEMU 生成 qcow2 差分盘，"
        "并在接收目录中仅靠选定底盘回读校验逐字节一致性。"
    ),
    version="1.0.0",
    lifespan=lifespan,
)


class MigrationRequest(BaseModel):
    base_filename: str = Field(
        ..., min_length=1, max_length=200, description="接收端样例 RAW 底盘文件名"
    )
    limit_bytes: int = Field(
        ..., ge=1, le=10**15, description="差分盘实际下载字节数上限（字节）"
    )


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "service": "gsb-diff-migration",
        "version": app.version,
        "data_dir": str(config.DATA_DIR),
        "qemu_img": config.QEMU_IMG,
        "qemu_io": config.QEMU_IO,
        "qemu_version": qemu.qemu_img_version(),
        "fixtures_ready": config.BASE_MANIFEST.exists()
        and config.SOURCE_DISK_QCOW2.exists(),
    }


@app.get("/api/bases")
def get_bases() -> dict[str, Any]:
    return {"bases": store.list_bases()}


@app.get("/api/state")
def get_state() -> dict[str, Any]:
    return {
        "bases": store.list_bases(),
        "last": store.load_last_artifact(),
        "attempts": store.list_attempts(),
    }


@app.post("/api/migrations")
def create_migration(request: MigrationRequest) -> dict[str, Any]:
    """Run one generation + read-back verification attempt."""
    # Validate the catalogue reference up front so that an internal KeyError
    # from the engine can never be misreported as an unknown chassis.
    try:
        store.get_base(request.base_filename)
        store.base_path_for(request.base_filename)
    except KeyError:
        raise HTTPException(
            status_code=400, detail=f"未知的接收端底盘：{request.base_filename}"
        )
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    try:
        return engine.run_migration(request.base_filename, request.limit_bytes)
    except Exception as exc:  # noqa: BLE001 - report as 500 with reason
        log.exception("migration request failed")
        raise HTTPException(status_code=500, detail=f"迁移生成失败：{exc}") from exc


@app.get("/api/artifact/last")
def get_last_artifact() -> dict[str, Any]:
    artifact = store.load_last_artifact()
    if artifact is None:
        raise HTTPException(
            status_code=404,
            detail="尚无「回读相符且未超限」的成功成品；请先成功生成一次差分盘。",
        )
    return artifact


@app.get("/download/last")
def download_last() -> FileResponse:
    """Download the latest successful differential qcow2.

    The file is always the artifact whose companion chassis metadata is shown
    on the page; failed attempts never replace it.
    """
    artifact = store.load_last_artifact()
    if artifact is None or not config.LAST_DIFF_QCOW2.exists():
        raise HTTPException(
            status_code=404,
            detail="当前没有可下载的成功成品（上次尝试未通过回读或字节上限）。",
        )
    download_name = artifact.get("download_name", "migration-diff.qcow2")
    return FileResponse(
        config.LAST_DIFF_QCOW2,
        media_type="application/octet-stream",
        filename=download_name,
    )


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return WEB_INDEX.read_text(encoding="utf-8")
