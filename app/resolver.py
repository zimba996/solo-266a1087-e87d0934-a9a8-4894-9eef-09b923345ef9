"""两台机器共用一份 wheel 包的依赖求解器。

规则（对应题目）：
* 两台机器安装同一个采集器版本；
* 预装包无依赖且不得换版，预装版本不满足条件即无解；
* 两台机器可以选不同的依赖版本；
* 同一 wheel 只带一份，体积按打包前文件长度合计；
* 纯 Python wheel 均兼容现场 Python，不做平台 / 解释器标签过滤；
* 依赖只含包名 + 版本条件（PEP 507/440），不处理环境标记/extras。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

from .models import BundlePlan, MachinePlan, PackagePin
from .wheelhouse import Wheel, Wheelhouse

# 单台机器可行解的枚举上限，防止异常仓导致的组合爆炸。
MAX_SOLUTIONS_PER_MACHINE = 5000


class ResolutionError(Exception):
    """无解类错误，error 字段供 API 直接返回。"""

    def __init__(
        self,
        error: str,
        reason: str,
        detail: Optional[str] = None,
        feasible_min_bytes: Optional[int] = None,
        limit_bytes: Optional[int] = None,
    ) -> None:
        super().__init__(reason)
        self.error = error
        self.reason = reason
        self.detail = detail
        self.feasible_min_bytes = feasible_min_bytes
        self.limit_bytes = limit_bytes


@dataclass
class MachineSolution:
    """一台机器的一个可行固定版本解。"""

    machine_id: str
    # canonical 名 -> 选中的 wheel（含预装包，预装包 wheel 可能为 None）
    chosen: Dict[str, Optional[Wheel]]
    reasons: Dict[str, str]  # canonical 名 -> preinstalled / resolved
    preinstalled: Dict[str, str]          # 原始名 -> 原始版本
    preinstalled_versions: Dict[str, Version]  # canonical 名 -> 版本

    def wheel_set(self) -> Set[str]:
        return {w.filename for w in self.chosen.values() if w is not None}


@dataclass
class _BacktrackState:
    chosen: Dict[str, Optional[Wheel]] = field(default_factory=dict)
    reasons: Dict[str, str] = field(default_factory=dict)
    remaining: List[Tuple[str, Requirement]] = field(default_factory=list)


def _spec_text(req: Requirement) -> str:
    return str(req.specifier) if req.specifier else "(任意版本)"


def _solve_one_machine(
    house: Wheelhouse,
    machine_id: str,
    collector_canonical: str,
    collector_version: Version,
    preinstalled: Dict[str, str],
) -> List[MachineSolution]:
    """回溯枚举单台机器的全部可行解（上限 MAX_SOLUTIONS_PER_MACHINE）。"""
    norm_pre: Dict[str, Version] = {}
    for raw_name, raw_ver in preinstalled.items():
        try:
            norm_pre[canonicalize_name(raw_name)] = Version(raw_ver)
        except Exception as exc:  # 版本号无法解析
            raise ResolutionError(
                "invalid_preinstalled",
                f"机器 {machine_id} 的预装包 {raw_name}=={raw_ver} 版本号无法解析",
                str(exc),
            )

    # 采集器若已预装，与“更新采集器”的固定版本冲突，直接无解。
    if collector_canonical in norm_pre and norm_pre[collector_canonical] != collector_version:
        raise ResolutionError(
            "unsatisfiable",
            f"机器 {machine_id} 已预装采集器且不得换版："
            f"现场 {norm_pre[collector_canonical]}，请求 {collector_version}",
        )

    collector_wheel = house.get(collector_canonical, collector_version)
    if collector_wheel is None:
        raise ResolutionError(
            "collector_not_found",
            f"wheel 仓中不存在采集器 {collector_canonical}=={collector_version}",
        )

    initial = _BacktrackState()
    initial.chosen[collector_canonical] = collector_wheel
    initial.reasons[collector_canonical] = "resolved"
    initial.remaining = [
        (canonicalize_name(r.name), r)
        for r in collector_wheel.requires
        if not r.marker
    ]

    solutions: List[MachineSolution] = []

    class _BranchDead(Exception):
        """当前候选分支自相矛盾（已选版本不满足新条件），回溯换下一个候选。"""

    def add_solution(state: _BacktrackState) -> None:
        if len(solutions) >= MAX_SOLUTIONS_PER_MACHINE:
            raise ResolutionError(
                "too_many_solutions",
                f"机器 {machine_id} 的可行解超过 {MAX_SOLUTIONS_PER_MACHINE} 个，"
                "依赖组合过多无法在限定内枚举，请收紧仓内版本",
            )
        solutions.append(
            MachineSolution(
                machine_id=machine_id,
                chosen=dict(state.chosen),
                reasons=dict(state.reasons),
                preinstalled=dict(preinstalled),
                preinstalled_versions=dict(norm_pre),
            )
        )

    def visit(state: _BacktrackState) -> None:
        """纯函数式回溯：每一步都复制状态，分支之间互不污染。"""
        chosen = dict(state.chosen)
        reasons = dict(state.reasons)
        remaining = list(state.remaining)

        # 消化所有“包已选定”的需求：校验版本条件。
        while remaining:
            req_canonical, req = remaining[-1]
            if req_canonical not in chosen:
                break
            remaining.pop()
            wheel = chosen[req_canonical]
            if wheel is None:  # 预装固定版本，冲突即整台机器无解
                if norm_pre[req_canonical] not in req.specifier:
                    raise ResolutionError(
                        "unsatisfiable",
                        f"机器 {machine_id} 的预装包 {req.name}=="
                        f"{norm_pre[req_canonical]} 不满足来自依赖链的条件 "
                        f"{_spec_text(req)}，且预装包不得换版",
                    )
            elif wheel.version not in req.specifier:
                # 普通已选版本冲突：当前候选分支死亡，回到上层换下一个候选。
                raise _BranchDead

        if not remaining:
            add_solution(
                _BacktrackState(chosen=chosen, reasons=reasons, remaining=remaining)
            )
            return

        req_canonical, req = remaining.pop()

        # 1) 预装包：无依赖、不得换版，只校验版本条件。
        if req_canonical in norm_pre:
            fixed = norm_pre[req_canonical]
            if fixed not in req.specifier:
                raise ResolutionError(
                    "unsatisfiable",
                    f"机器 {machine_id} 的预装包 {req.name}=={fixed} "
                    f"不满足条件 {_spec_text(req)}，且预装包不得换版",
                )
            chosen[req_canonical] = None  # None 表示由现场提供，不带 wheel
            reasons[req_canonical] = "preinstalled"
            visit(_BacktrackState(chosen=chosen, reasons=reasons,
                                  remaining=remaining))
            return

        # 2) 仓内候选：版本从高到低回溯。
        candidates = house.candidates(req_canonical, req.specifier)
        if not candidates:
            avail = ", ".join(str(v) for v in house.versions(req_canonical)) or "仓内无此包"
            raise ResolutionError(
                "unsatisfiable",
                f"机器 {machine_id} 找不到满足 {req.name} {_spec_text(req)} 的 wheel",
                f"仓内可用版本: {avail}",
            )

        for wheel in candidates:
            child = _BacktrackState(
                chosen=dict(chosen), reasons=dict(reasons),
                remaining=list(remaining),
            )
            child.chosen[req_canonical] = wheel
            child.reasons[req_canonical] = "resolved"
            for sub in wheel.requires:
                if sub.marker:
                    # 题目约定依赖只写包名和版本条件；出现标记属于仓数据不合规。
                    raise ResolutionError(
                        "unsupported_requirement",
                        f"wheel {wheel.filename} 的依赖 {sub} 带环境标记，"
                        "本服务只支持包名+版本条件",
                    )
                child.remaining.append((canonicalize_name(sub.name), sub))
            try:
                visit(child)
            except _BranchDead:
                continue

    try:
        visit(initial)
    except _BranchDead as exc:  # 顶层只剩矛盾分支
        raise ResolutionError(
            "unsatisfiable", f"机器 {machine_id} 无可行安装组合"
        ) from exc
    if not solutions:  # 理论上 visit 无解会抛错，这里做防御
        raise ResolutionError("unsatisfiable", f"机器 {machine_id} 无可行安装组合")
    return solutions


def _solution_to_plan(
    house: Wheelhouse,
    solution: MachineSolution,
    collector_canonical: str,
) -> MachinePlan:
    pins: List[PackagePin] = []
    total = 0
    for canonical, wheel in solution.chosen.items():
        reason = solution.reasons[canonical]
        if wheel is None:
            # 预装包：仓里不一定有对应 wheel，清单只固定名字与版本。
            version = solution.preinstalled_versions[canonical]
            pins.append(
                PackagePin(
                    name=canonical, version=str(version), wheel="", bytes=0,
                    reason="preinstalled",
                )
            )
            continue
        pins.append(
            PackagePin(
                name=wheel.name,
                version=str(wheel.version),
                wheel=wheel.filename,
                bytes=wheel.size,
                reason=reason,
            )
        )
        total += wheel.size

    # 采集器固定排第一，其余按包名排序，清单稳定可读。
    pins.sort(key=lambda p: (p.name != _display_collector(house, collector_canonical), p.name))
    return MachinePlan(
        machine_id=solution.machine_id, install=pins, total_bytes=total
    )


def _display_collector(house: Wheelhouse, canonical: str) -> str:
    versions = house.versions(canonical)
    if not versions:
        return canonical
    wheel = house.get(canonical, versions[-1])
    return wheel.name if wheel else canonical


def resolve_bundle(house: Wheelhouse, req) -> BundlePlan:
    """主入口：返回体积最优的双机打包方案，无解 / 超额时抛 ResolutionError。"""
    collector_canonical = canonicalize_name(req.collector)
    try:
        collector_version = Version(req.collector_version)
    except Exception as exc:
        raise ResolutionError(
            "invalid_request",
            f"采集器版本号无法解析: {req.collector_version}", str(exc)
        )

    machine_solutions: List[List[MachineSolution]] = []
    for spec in req.machines:
        machine_solutions.append(
            _solve_one_machine(
                house,
                spec.machine_id,
                collector_canonical,
                collector_version,
                spec.preinstalled,
            )
        )

    # 枚举两台机器解的笛卡尔组合，取并集 wheel 体积最小者。
    best: Optional[Tuple[int, MachineSolution, MachineSolution]] = None
    if len(machine_solutions) == 1:
        for sol in machine_solutions[0]:
            size = sum(house.by_filename(f).size for f in sol.wheel_set())
            if best is None or size < best[0]:
                best = (size, sol, sol)
    else:
        left, right = machine_solutions
        for a in left:
            set_a = a.wheel_set()
            for b in right:
                union = set_a | b.wheel_set()
                size = sum(house.by_filename(f).size for f in union)
                if best is None or size < best[0]:
                    best = (size, a, b)

    assert best is not None
    min_bytes, sol_a, sol_b = best

    if min_bytes > req.max_bytes:
        raise ResolutionError(
            "over_limit",
            f"所有可行安装组合的最小 wheel 并集体积为 {min_bytes} 字节，"
            f"超过携带上限 {req.max_bytes} 字节",
            detail="可放宽 max_bytes，或在仓内增加更小的可选依赖版本",
            feasible_min_bytes=min_bytes,
            limit_bytes=req.max_bytes,
        )

    plans = [_solution_to_plan(house, sol_a, collector_canonical)]
    if len(machine_solutions) == 2:
        plans.append(_solution_to_plan(house, sol_b, collector_canonical))

    union_wheels = sorted(set(sol_a.wheel_set()) | set(sol_b.wheel_set()))
    return BundlePlan(
        collector=req.collector,
        collector_version=req.collector_version,
        wheels=union_wheels,
        total_bytes=min_bytes,
        max_bytes=req.max_bytes,
        machines=plans,
    )
