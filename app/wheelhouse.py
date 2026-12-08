"""本地小型 wheel 仓的读取与索引。

仓内只放纯 Python wheel（py2.py3 / py3，无平台标签），且题目保证都兼容
现场 Python 版本，因此这里不再按解释器 / ABI / 平台标签过滤，只按
PEP 427 文件名与 wheel 内 METADATA 建索引。

一致性约定（对应“宿主机原子替换同名 wheel”）：

* 一次请求使用的是一份**不可变快照**：wheel 的元数据、文件长度和原始字节
  都在载入时读进内存，后续求解、限额核算、清单和 ZIP 只使用这份快照；
* 载入前后各扫描一次仓库指纹（文件名、长度、mtime_ns、inode、device）。
  两次指纹不同说明读取期间仓库发生了变化，整份快照作废并重试；
* 若仓库持续变化、重试后仍无法取得一致快照，抛 WheelhouseUnstable，
  API 返回可重试错误且不发 ZIP；
* 同名文件的原子替换会改变 inode / mtime，即使新旧文件长度相同也能识别，
  因此换包完成后的新请求会按新仓求解，不会沿用旧索引。
"""
from __future__ import annotations

import hashlib
import io
import os
import time
import zipfile
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

WHEEL_SUFFIX = ".whl"
_METADATA_SUFFIX = ".dist-info/METADATA"

# 仓库指纹中每个文件的关键 stat 字段：长度 + 纳秒 mtime/ctime + inode + device。
# 原子替换同名文件会换 inode，因此等长替换也能被发现。
StatToken = Tuple[int, int, int, int, int]

# 载入快照时的默认重试次数与退避基数（秒）。
DEFAULT_LOAD_ATTEMPTS = 6
DEFAULT_RETRY_DELAY = 0.01


class WheelhouseUnstable(Exception):
    """仓库在读取期间持续变化，无法取得某一完整状态的快照。"""


class _ScanRace(Exception):
    """内部信号：扫描/读取期间发现仓库发生变化，需要整体重试。"""


@dataclass(frozen=True)
class Wheel:
    """仓里一个 wheel 文件的解析结果（不可变快照条目）。

    ``data`` 是载入时的完整文件字节；打包时只写这份字节，绝不再回读磁盘，
    从而保证清单长度、total_bytes 与 ZIP 内容来自同一个仓状态。
    """

    filename: str
    name: str          # 规范化前的原始发行名（取自 METADATA，回退到文件名）
    canonical: str     # PEP 503 规范化名
    version: Version
    requires: List[Requirement]
    size: int          # 打包前文件长度（即 len(data)）
    digest: str        # sha256，便于核对
    data: bytes = field(repr=False)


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


def _stat_token(st: os.stat_result) -> StatToken:
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino, st.st_dev)


def _scan(directory: str) -> Dict[str, StatToken]:
    """扫描仓库内全部 .whl 的指纹。

    文件在扫描/stat 之间消失（原子替换的瞬间）视为仓库正在变化，
    抛 _ScanRace 由调用方重试。
    """
    try:
        entries = list(os.scandir(directory))
    except FileNotFoundError as exc:
        raise _ScanRace(f"仓库目录在扫描时消失: {directory}") from exc

    tokens: Dict[str, StatToken] = {}
    for entry in entries:
        if not entry.name.endswith(WHEEL_SUFFIX):
            continue
        try:
            st = entry.stat()
        except FileNotFoundError as exc:
            raise _ScanRace(f"wheel 文件在扫描时消失: {entry.name}") from exc
        tokens[entry.name] = _stat_token(st)
    return tokens


class Wheelhouse:
    """wheel 仓内存索引：canonical 名 -> 版本 -> Wheel。"""

    def __init__(self, directory: str) -> None:
        self.directory = os.path.abspath(directory)
        self._index: Dict[str, Dict[Version, Wheel]] = {}
        self._by_filename: Dict[str, Wheel] = {}
        # 本快照对应的仓库指纹，用于缓存校验。
        self.fingerprint: Dict[str, StatToken] = {}

    # ---- 载入 ----
    @classmethod
    def fingerprint_for(cls, directory: str) -> Dict[str, StatToken]:
        """返回仓库当前指纹；扫描中发生变化则抛 WheelhouseUnstable。"""
        directory = os.path.abspath(directory)
        if not os.path.isdir(directory):
            raise FileNotFoundError(f"wheel 仓目录不存在: {directory}")
        try:
            return _scan(directory)
        except _ScanRace as exc:
            raise WheelhouseUnstable(str(exc)) from exc

    @classmethod
    def load(
        cls,
        directory: str,
        *,
        attempts: int = DEFAULT_LOAD_ATTEMPTS,
        retry_delay: float = DEFAULT_RETRY_DELAY,
    ) -> "Wheelhouse":
        """载入一份一致的不可变快照；仓库持续变化时抛 WheelhouseUnstable。"""
        directory = os.path.abspath(directory)
        if not os.path.isdir(directory):
            raise FileNotFoundError(f"wheel 仓目录不存在: {directory}")

        last_error: Optional[Exception] = None
        for attempt in range(attempts):
            try:
                return cls._load_once(directory)
            except _ScanRace as exc:
                last_error = exc
                if attempt + 1 < attempts:
                    time.sleep(retry_delay * (2 ** attempt))
        raise WheelhouseUnstable(
            f"wheel 仓 {directory} 在读取期间持续变化，"
            f"{attempts} 次重试仍无法取得一致快照: {last_error}"
        )

    @classmethod
    def _load_once(cls, directory: str) -> "Wheelhouse":
        """单次快照读取：前后指纹必须一致，否则抛 _ScanRace。"""
        before = _scan(directory)
        loaded: Dict[str, bytes] = {}
        for filename, token in before.items():
            path = os.path.join(directory, filename)
            try:
                with open(path, "rb") as fh:
                    try:
                        open_token = _stat_token(os.fstat(fh.fileno()))
                        data = fh.read()
                        close_token = _stat_token(os.fstat(fh.fileno()))
                    except FileNotFoundError as exc:
                        raise _ScanRace(
                            f"wheel 文件在读取时消失: {filename}"
                        ) from exc
            except FileNotFoundError as exc:
                raise _ScanRace(f"wheel 文件在读取时消失: {filename}") from exc
            except PermissionError as exc:
                raise _ScanRace(f"wheel 文件在读取时不可访问: {filename}") from exc
            # 打开、读完整、关闭三次 stat 都必须是扫描时看到的同一个文件；
            # 原子替换会换 inode，等长替换同样能被发现。
            if open_token != token or close_token != token or len(data) != token[0]:
                raise _ScanRace(f"wheel 文件在读取期间被替换: {filename}")
            loaded[filename] = data
        after = _scan(directory)
        if before != after:
            raise _ScanRace("仓库目录在读取期间发生变化")

        house = cls(directory)
        for filename, data in loaded.items():
            house._ingest(filename, data)
        house.fingerprint = after
        return house

    def _ingest(self, filename: str, data: bytes) -> None:
        file_name_name, file_name_version = _parse_wheel_filename(filename)
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            requires_raw, meta_name, meta_version = _read_metadata(zf)
        # 以 METADATA 为准，文件名只做兜底与展示。
        name = meta_name or file_name_name
        version = Version(meta_version or file_name_version)
        requires = [Requirement(r) for r in requires_raw]
        wheel = Wheel(
            filename=filename,
            name=name,
            canonical=canonicalize_name(name),
            version=version,
            requires=requires,
            size=len(data),
            digest=hashlib.sha256(data).hexdigest(),
            data=data,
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
