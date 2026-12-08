"""FastAPI 入口：读取本地 wheel 仓，为两台离线工控机规划并打包。

一致性策略（对应“宿主机原子替换同名 wheel”）：
* 每个请求开始时取一份**一致快照**（见 wheelhouse.Wheelhouse.load）：
  文件名、元数据、文件长度和字节全部来自同一个仓状态；
* 求解、限额核算、逐机清单和 ZIP 都只使用这份快照，请求期间即使发生换包
  也不影响本次结果；
* 缓存按仓库指纹校验：请求开始时若发现仓库已变化（含等长原子替换），
  立即载入新快照，因此换包完成后发起的请求一定按新仓求解与打包；
* 若仓库在读取期间持续变化，取不到一致快照，则返回 503 +
  ``wheelhouse_unstable``（附 ``Retry-After``），**不发 ZIP**；
  仓库稳定后客户端直接重试原请求即可，届时按新仓判定。
"""
from __future__ import annotations

import io
import os
import threading
from typing import Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse

from .models import BundleError, BundlePlan, BundleRequest
from .packaging import BundleConsistencyError, build_bundle_zip
from .resolver import ResolutionError, resolve_bundle
from .wheelhouse import Wheelhouse, WheelhouseUnstable

app = FastAPI(
    title="离线采集器打包服务",
    version="1.0.0",
    description=(
        "读取本地纯 Python wheel 仓，按两台工控机的预装包与字节上限，"
        "求解一份去重的离线安装包。"
    ),
)
_house: Optional[Wheelhouse] = None
_house_lock = threading.Lock()


def _wheelhouse_dir() -> str:
    return os.path.abspath(os.environ.get("WHEELHOUSE_DIR", "/data/wheelhouse"))


def get_house() -> Wheelhouse:
    """返回与当前仓库状态一致的快照（带缓存）。

    缓存按仓库指纹校验：目录切换或任意 wheel 变化（含等长原子替换）都会
    重新载入，因此“换包完成后发起的请求”一定按新仓求解。
    仓库持续变化取不到一致快照时抛 WheelhouseUnstable。
    """
    global _house
    directory = _wheelhouse_dir()
    with _house_lock:
        if _house is not None and _house.directory == directory:
            try:
                current = Wheelhouse.fingerprint_for(directory)
            except WheelhouseUnstable:
                # 扫描时文件正在消失/替换：交给带退避重试的载入流程处理。
                current = None
            if current is not None and current == _house.fingerprint:
                return _house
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


def _raise_unstable(exc: WheelhouseUnstable) -> None:
    """仓库读取期间持续变化：可重试错误，不发 ZIP。"""
    payload = BundleError(
        error="wheelhouse_unstable",
        reason="wheel 仓在本次请求期间持续变化，无法取得一致快照",
        detail=str(exc),
    ).model_dump(exclude_none=True)
    raise HTTPException(
        status_code=503,
        detail=payload,
        headers={"Retry-After": "1"},
    )


def _plan_or_error(payload: dict) -> tuple[BundlePlan, Wheelhouse]:
    request = BundleRequest(**payload)
    try:
        house = get_house()
    except WheelhouseUnstable as exc:
        _raise_unstable(exc)
    try:
        plan = resolve_bundle(house, request)
    except ResolutionError as exc:
        _raise_resolution_error(exc)
    return plan, house


@app.get("/health")
def health() -> dict:
    try:
        house = get_house()
    except WheelhouseUnstable as exc:
        _raise_unstable(exc)
    wheels = list(house.wheels())
    return {
        "status": "ok",
        "wheelhouse": house.directory,
        "wheel_count": len(wheels),
    }


@app.get("/wheels")
def list_wheels() -> dict:
    """列出仓内全部 wheel 及其体积、依赖，方便值班员核对。"""
    try:
        house = get_house()
    except WheelhouseUnstable as exc:
        _raise_unstable(exc)
    items = []
    for wheel in sorted(house.wheels(), key=lambda w: (w.canonical, w.version)):
        items.append(
            {
                "filename": wheel.filename,
                "name": wheel.name,
                "version": str(wheel.version),
                "bytes": wheel.size,
                "sha256": wheel.digest,
                "requires": [str(r) for r in wheel.requires],
            }
        )
    return {"wheelhouse": house.directory, "wheels": items}


@app.post("/bundle/plan", response_model=BundlePlan)
def plan_bundle(payload: dict) -> BundlePlan:
    """只规划不发包：返回 wheel 并集、总体积与各机固定版本清单。"""
    plan, _house = _plan_or_error(payload)
    return plan


@app.post("/bundle/download")
def download_bundle(payload: dict) -> StreamingResponse:
    """规划成功后直接返回 ZIP；失败返回结构化错误，不发任何包。"""
    plan, house = _plan_or_error(payload)
    try:
        data, zip_name = build_bundle_zip(house, plan)
    except BundleConsistencyError as exc:
        # 方案与快照字节对不上（不应发生）：按可重试错误处理，绝不发半成品 ZIP。
        _raise_unstable(WheelhouseUnstable(str(exc)))
    return StreamingResponse(
        io.BytesIO(data),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{zip_name}"',
            "X-Bundle-Total-Bytes": str(plan.total_bytes),
            "X-Bundle-Wheel-Count": str(len(plan.wheels)),
        },
    )
