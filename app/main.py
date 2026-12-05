"""FastAPI application for the QEMU differential-disk migration workbench.

Besides the differential migration / publishing flow, the service runs the
two-round QEMU x86 boot drill (``app.drill``) against published sample
products and exposes the product catalogue and drill reports to the page.
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse
from pydantic import BaseModel, Field

from . import config, drill, engine, qemu, store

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
            "fixtures ready v%s: %s | qemu=%s | boot guest=%s",
            manifest.get("fixture_version"),
            [b["filename"] for b in manifest.get("bases", [])],
            manifest.get("qemu_version"),
            bool(manifest.get("boot_guest")),
        )
    except Exception:
        log.exception("fixture initialisation failed; API will still start")

    # Make sure the drill page always has at least one published, bootable
    # sample product to select: adopt a pre-existing last artifact or run the
    # reference A/64MiB migration once.  This is independent of the request
    # path and never blocks later migrations (their own lock is short).
    try:
        products = store.list_products()
        if not products and config.LAST_ARTIFACT_JSON.exists():
            last_artifact = store.load_last_artifact()
            if last_artifact is not None:
                store.import_last_as_product(last_artifact)
                products = store.list_products()
        if not products:
            log.info("no published products yet; seeding reference bootable sample (base A, 64 MiB)")
            seed_meta = engine.run_migration(
                "chassis-sample-a.raw", config.DISK_VIRTUAL_SIZE
            )
            log.info(
                "seed product published: attempt=%s status=%s",
                seed_meta.get("attempt_id"), seed_meta.get("status"),
            )
    except Exception:
        log.exception("default sample product seeding failed")

    # Reports from a process that died mid-drill are marked interrupted and
    # their temporary disks are removed.
    try:
        drill.runner.recover_interrupted()
    except Exception:
        log.exception("drill recovery failed")

    yield


app = FastAPI(
    title="异地机房差分盘迁移 + QEMU 重启试机工作台",
    description=(
        "选择接收端样例 RAW 底盘生成并发布 qcow2 差分成品；对已发布的可启动样例成品"
        "执行两轮 QEMU x86 启动演练（首轮写试机标记并经串口确认后关机，"
        "次轮用同一张演练盘读回标记），明确报告失败的启动轮次。"
    ),
    version="2.0.0",
    lifespan=lifespan,
)


class MigrationRequest(BaseModel):
    base_filename: str = Field(
        ..., min_length=1, max_length=200, description="接收端样例 RAW 底盘文件名"
    )
    limit_bytes: int = Field(
        ..., ge=1, le=10**15, description="差分盘实际下载字节数上限（字节）"
    )


class DrillRequest(BaseModel):
    product_id: str = Field(..., min_length=1, max_length=120, description="已发布样例成品编号")
    round_timeout_seconds: int | None = Field(
        default=None,
        ge=config.DRILL_TIMEOUT_MIN,
        le=config.DRILL_TIMEOUT_MAX,
        description="每轮 QEMU 启动的超时秒数（默认取服务端配置）",
    )


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "ok": True,
        "service": "gsb-diff-migration-drill",
        "version": app.version,
        "data_dir": str(config.DATA_DIR),
        "qemu_img": config.QEMU_IMG,
        "qemu_io": config.QEMU_IO,
        "qemu_version": qemu.qemu_img_version(),
        "qemu_system": config.QEMU_SYSTEM,
        "qemu_system_version": qemu.qemu_system_version(),
        "qemu_system_available": qemu.qemu_system_available(),
        "accel": drill.detect_accel(),
        "boot_guest_ready": config.BOOT_SECTOR_BIN.is_file(),
        "fixture_version": config.FIXTURE_VERSION,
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
        "products": store.list_products(),
        "drills": store.list_drill_reports(limit=10),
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


# ---------------------------------------------------------------------------
# Published sample products + two-round boot drill
# ---------------------------------------------------------------------------

@app.get("/api/products")
def list_products() -> dict[str, Any]:
    return {"products": store.list_products()}


@app.get("/api/products/{product_id}")
def get_product(product_id: str) -> dict[str, Any]:
    try:
        return store.get_product(product_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"未知的已发布成品：{product_id}") from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/products/{product_id}/download")
def download_product(product_id: str) -> FileResponse:
    try:
        product = store.get_product(product_id)
        diff_path = store.product_diff_path(product_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"未知的已发布成品：{product_id}") from None
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return FileResponse(
        diff_path,
        media_type="application/octet-stream",
        filename=product.get("download_name", f"{product_id}.qcow2"),
    )


@app.post("/api/drills")
def create_drill(request: DrillRequest) -> dict[str, Any]:
    """Start a background two-round QEMU boot drill for a published product."""
    try:
        product = store.get_product(request.product_id)
    except KeyError:
        raise HTTPException(
            status_code=404,
            detail=f"未知的已发布成品：{request.product_id}；请先在上方生成并发布一份成品。",
        ) from None
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    timeout = request.round_timeout_seconds or config.DRILL_DEFAULT_TIMEOUT
    if not qemu.qemu_system_available():
        raise HTTPException(
            status_code=503,
            detail=(
                f"QEMU x86 系统模拟器不可用（{config.QEMU_SYSTEM}）；"
                "Docker 镜像需安装 qemu-system-x86。"
            ),
        )
    try:
        return drill.runner.start(product, timeout)
    except Exception as exc:  # noqa: BLE001
        log.exception("failed to start drill")
        raise HTTPException(status_code=500, detail=f"试机演练启动失败：{exc}") from exc


@app.get("/api/drills")
def list_drills() -> dict[str, Any]:
    return {"drills": drill.runner.list_recent(limit=50)}


@app.get("/api/drills/{drill_id}")
def get_drill(drill_id: str) -> dict[str, Any]:
    try:
        report = drill.runner.get(drill_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if report is None:
        raise HTTPException(status_code=404, detail=f"未知的演练记录：{drill_id}")
    return report


@app.post("/api/drills/{drill_id}/cancel")
def cancel_drill(drill_id: str) -> dict[str, Any]:
    try:
        report = drill.runner.cancel(drill_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if report is None:
        raise HTTPException(status_code=404, detail=f"未知的演练记录：{drill_id}")
    return report


@app.get("/api/drills/{drill_id}/serial/{round_no}")
def drill_serial(drill_id: str, round_no: int) -> PlainTextResponse:
    if round_no not in (1, 2):
        raise HTTPException(status_code=400, detail="round_no 只支持 1 或 2")
    try:
        report = drill.runner.get(drill_id)
        log_path = store.drill_dir(drill_id) / f"round{round_no}-serial.log"
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if report is None:
        raise HTTPException(status_code=404, detail=f"未知的演练记录：{drill_id}")
    if not log_path.is_file():
        raise HTTPException(status_code=404, detail=f"第 {round_no} 轮串口日志尚未生成")
    return PlainTextResponse(
        log_path.read_text(encoding="utf-8", errors="replace"),
        media_type="text/plain; charset=utf-8",
    )
