"""FastAPI 入口：读取本地 wheel 仓，为两台离线工控机规划并打包。"""
from __future__ import annotations

import io
import os
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, StreamingResponse

from .models import BundleError, BundlePlan, BundleRequest
from .packaging import build_bundle_zip
from .resolver import ResolutionError, resolve_bundle
from .wheelhouse import Wheelhouse

app = FastAPI(
    title="离线采集器打包服务",
    version="1.0.0",
    description=(
        "读取本地纯 Python wheel 仓，按两台工控机的预装包与字节上限，"
        "求解一份去重的离线安装包。"
    ),
)
_house: Optional[Wheelhouse] = None


def get_house() -> Wheelhouse:
    """延迟加载，便于测试用环境变量切换仓目录。"""
    global _house
    directory = os.path.abspath(os.environ.get("WHEELHOUSE_DIR", "/data/wheelhouse"))
    if _house is None or _house.directory != directory:
        _house = Wheelhouse.load(directory)
    return _house


def _raise_resolution_error(exc: ResolutionError) -> None:
    payload = BundleError(
        error=exc.error,
        reason=exc.reason,
        detail=exc.detail,
        feasible_min_bytes=getattr(exc, "feasible_min_bytes", None),
        limit_bytes=getattr(exc, "limit_bytes", None),
    ).model_dump(exclude_none=True)
    status = 422 if exc.error in {"unsatisfiable", "over_limit"} else 400
    raise HTTPException(status_code=status, detail=payload)


@app.get("/health")
def health() -> dict:
    house = get_house()
    wheels = list(house.wheels())
    return {
        "status": "ok",
        "wheelhouse": house.directory,
        "wheel_count": len(wheels),
    }


@app.get("/wheels")
def list_wheels() -> dict:
    """列出仓内全部 wheel 及其体积、依赖，方便值班员核对。"""
    house = get_house()
    items = []
    for wheel in sorted(house.wheels(), key=lambda w: (w.canonical, w.version)):
        items.append(
            {
                "filename": wheel.filename,
                "name": wheel.name,
                "version": str(wheel.version),
                "bytes": wheel.size,
                "requires": [str(r) for r in wheel.requires],
            }
        )
    return {"wheelhouse": house.directory, "wheels": items}


def _plan_or_error(payload: dict) -> BundlePlan:
    request = BundleRequest(**payload)
    house = get_house()
    try:
        return resolve_bundle(house, request)
    except ResolutionError as exc:
        _raise_resolution_error(exc)


@app.post("/bundle/plan", response_model=BundlePlan)
def plan_bundle(payload: dict) -> BundlePlan:
    """只规划不发包：返回 wheel 并集、总体积与各机固定版本清单。"""
    return _plan_or_error(payload)


@app.post("/bundle/download")
def download_bundle(payload: dict) -> StreamingResponse:
    """规划成功后直接返回 ZIP；失败返回结构化错误，不发任何包。"""
    plan = _plan_or_error(payload)
    data, zip_name = build_bundle_zip(get_house(), plan)
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{zip_name}"',
            "X-Bundle-Total-Bytes": str(plan.total_bytes),
            "X-Bundle-Wheel-Count": str(len(plan.wheels)),
        },
    )
