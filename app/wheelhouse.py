"""本地小型 wheel 仓的读取与索引。

仓内只放纯 Python wheel（py2.py3 / py3，无平台标签），且题目保证都兼容
现场 Python 版本，因此这里不再按解释器 / ABI / 平台标签过滤，只按
PEP 427 文件名与 wheel 内 METADATA 建索引。
"""
from __future__ import annotations

import os
import zipfile
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

WHEEL_SUFFIX = ".whl"
_METADATA_SUFFIX = ".dist-info/METADATA"


@dataclass(frozen=True)
class Wheel:
    """仓里一个 wheel 文件的解析结果。"""

    filename: str
    path: str
    name: str          # 规范化前的原始发行名（取自文件名）
    canonical: str     # PEP 503 规范化名
    version: Version
    requires: List[Requirement]
    size: int          # 打包前文件长度


def _parse_wheel_filename(filename: str) -> tuple[str, str]:
    """PEP 427：{distribution}-{version}(-{build})?-{python}-{abi}-{plat}.whl"""
    if not filename.endswith(WHEEL_SUFFIX):
        raise ValueError(f"不是 wheel 文件: {filename}")
    stem = filename[: -len(WHEEL_SUFFIX)]
    parts = stem.split("-")
    if len(parts) < 5:
        raise ValueError(f"wheel 文件名不符合 PEP 427: {filename}")
    distribution, version = parts[0], parts[1]
    return distribution, version


def _read_metadata(zf: zipfile.ZipFile) -> tuple[List[str], str, str]:
    """返回 (Requires-Dist 原文列表, Name, Version)。"""
    meta_name: Optional[str] = None
    for name in zf.namelist():
        if name.endswith(_METADATA_SUFFIX):
            meta_name = name
            break
    if meta_name is None:
        raise ValueError("wheel 内找不到 .dist-info/METADATA")
    requires_raw: List[str] = []
    dist_name = version = ""
    with zf.open(meta_name) as fh:
        for raw in fh.read().decode("utf-8").splitlines():
            if raw.startswith("Requires-Dist:"):
                requires_raw.append(raw.split(":", 1)[1].strip())
            elif raw.startswith("Name:"):
                dist_name = raw.split(":", 1)[1].strip()
            elif raw.startswith("Version:"):
                version = raw.split(":", 1)[1].strip()
    return requires_raw, dist_name, version


class Wheelhouse:
    """wheel 仓内存索引：canonical 名 -> 版本 -> Wheel。"""

    def __init__(self, directory: str) -> None:
        self.directory = os.path.abspath(directory)
        self._index: Dict[str, Dict[Version, Wheel]] = {}
        self._by_filename: Dict[str, Wheel] = {}

    @classmethod
    def load(cls, directory: str) -> "Wheelhouse":
        house = cls(directory)
        if not os.path.isdir(house.directory):
            raise FileNotFoundError(f"wheel 仓目录不存在: {house.directory}")
        for entry in sorted(os.listdir(house.directory)):
            if not entry.endswith(WHEEL_SUFFIX):
                continue
            house._ingest(os.path.join(house.directory, entry), entry)
        return house

    def _ingest(self, path: str, filename: str) -> None:
        file_name_name, file_name_version = _parse_wheel_filename(filename)
        with zipfile.ZipFile(path) as zf:
            requires_raw, meta_name, meta_version = _read_metadata(zf)
        # 以 METADATA 为准，文件名只做兜底与展示。
        name = meta_name or file_name_name
        version = Version(meta_version or file_name_version)
        requires = [Requirement(r) for r in requires_raw]
        wheel = Wheel(
            filename=filename,
            path=path,
            name=name,
            canonical=canonicalize_name(name),
            version=version,
            requires=requires,
            size=os.path.getsize(path),
        )
        self._index.setdefault(wheel.canonical, {})[version] = wheel
        self._by_filename[filename] = wheel

    # ---- 查询 ----
    def get(self, canonical: str, version: Version) -> Optional[Wheel]:
        return self._index.get(canonicalize_name(canonical), {}).get(version)

    def versions(self, canonical: str) -> List[Version]:
        return sorted(self._index.get(canonicalize_name(canonical), {}).keys())

    def wheels(self) -> Iterable[Wheel]:
        for by_ver in self._index.values():
            yield from by_ver.values()

    def by_filename(self, filename: str) -> Optional[Wheel]:
        return self._by_filename.get(filename)

    def candidates(self, canonical: str, specifier) -> List[Wheel]:
        """返回满足版本条件的 wheel，版本从高到低。"""
        out = [
            w
            for ver, w in self._index.get(canonicalize_name(canonical), {}).items()
            if ver in specifier
        ]
        return sorted(out, key=lambda w: w.version, reverse=True)
