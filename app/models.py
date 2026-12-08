"""请求 / 响应数据模型。"""
from __future__ import annotations

from typing import Dict, List, Optional

from pydantic import BaseModel, Field, field_validator


class MachineSpec(BaseModel):
    """一台工控机的现场约束。"""

    machine_id: str = Field(..., description="机器标识，如 machine-a")
    preinstalled: Dict[str, str] = Field(
        default_factory=dict,
        description="预装且不得换版的包：包名 -> 固定版本",
    )


class BundleRequest(BaseModel):
    """打包请求：同一个采集器版本 + 两台机器的现场情况。"""

    collector: str = Field(..., description="采集器发行包名（wheel 仓内必须存在）")
    collector_version: str = Field(..., description="两台机器统一安装的采集器版本")
    machines: List[MachineSpec] = Field(..., min_length=1, max_length=2)
    max_bytes: int = Field(..., gt=0, description="可携带的 wheel 文件总字节上限（打包前长度）")

    @field_validator("collector")
    @classmethod
    def _normalize_name(cls, v: str) -> str:
        return v.strip()


class PackagePin(BaseModel):
    """单台机器清单中的一个固定版本包。"""

    name: str
    version: str
    wheel: str = Field(..., description="对应 wheel 文件名")
    bytes: int = Field(..., description="wheel 文件长度（打包前）")
    reason: str = Field(..., description="preinstalled=现场预装不换版；resolved=本次解出")


class MachinePlan(BaseModel):
    machine_id: str
    install: List[PackagePin] = Field(
        ..., description="固定版本安装清单，采集器排在最前，其后按包名排序"
    )
    total_bytes: int = Field(..., description="本机清单里 wheel 的长度合计（共享包仍各计一次）")


class BundlePlan(BaseModel):
    collector: str
    collector_version: str
    wheels: List[str] = Field(..., description="实际需要携带的 wheel 文件名（去重，去重后的并集）")
    total_bytes: int = Field(..., description="携带 wheel 的打包前文件长度合计（共享只算一份）")
    max_bytes: int
    machines: List[MachinePlan]


class BundleError(BaseModel):
    error: str
    reason: str
    detail: Optional[str] = None
    feasible_min_bytes: Optional[int] = Field(
        None, description="over_limit 时给出可行解的最小并集体积"
    )
    limit_bytes: Optional[int] = None
