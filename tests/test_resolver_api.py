"""求解器与 API 的端到端测试。"""
from __future__ import annotations

import io
import json
import os
import zipfile

import pytest
from fastapi.testclient import TestClient

from packaging.specifiers import SpecifierSet

from app.main import app
from app.resolver import ResolutionError, resolve_bundle
from app.models import BundleRequest, MachineSpec
from app.wheelhouse import Wheelhouse

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WHEELHOUSE = os.path.join(REPO_ROOT, "tests", "fixtures", "wheelhouse")


@pytest.fixture(scope="module")
def house() -> Wheelhouse:
    return Wheelhouse.load(WHEELHOUSE)


@pytest.fixture(scope="module")
def client() -> TestClient:
    os.environ["WHEELHOUSE_DIR"] = WHEELHOUSE
    import app.main as main
    main._house = None  # 强制按新环境变量重载
    with TestClient(app) as c:
        yield c


def _req(max_bytes: int, pre_a=None, pre_b=None) -> BundleRequest:
    pre_a = pre_a or {}
    pre_b = pre_b or {}
    return BundleRequest(
        collector="collector",
        collector_version="1.0.0",
        machines=[
            MachineSpec(machine_id="machine-a", preinstalled=pre_a),
            MachineSpec(machine_id="machine-b", preinstalled=pre_b),
        ],
        max_bytes=max_bytes,
    )


def test_wheelhouse_index(house: Wheelhouse) -> None:
    assert len(list(house.wheels())) == 8
    candidates = house.candidates("lib-b", SpecifierSet(">=2.0"))
    assert [str(w.version) for w in candidates] == ["2.1.0", "2.0.0"]


def test_minimum_union_picks_lowest_versions(house: Wheelhouse) -> None:
    plan = resolve_bundle(house, _req(max_bytes=10_000_000))
    # 两台机器无预装，最小体积解都选最低版本。
    expected_wheels = {
        "collector-1.0.0-py3-none-any.whl",
        "lib_a-1.0.0-py3-none-any.whl",
        "lib_b-2.0.0-py3-none-any.whl",
        "lib_c-1.0.0-py3-none-any.whl",
    }
    assert set(plan.wheels) == expected_wheels
    expected_total = sum(house.by_filename(f).size for f in expected_wheels)
    assert plan.total_bytes == expected_total
    for machine in plan.machines:
        names = {p.name: p.version for p in machine.install if p.reason == "resolved"}
        assert names == {"collector": "1.0.0", "lib-a": "1.0.0",
                         "lib-b": "2.0.0", "lib-c": "1.0.0"}
        assert machine.install[0].name == "collector"


def test_different_machines_different_versions_shared_wheel_counted_once(
    house: Wheelhouse,
) -> None:
    # machine-a 预装 lib-a 1.1.0（满足 <2.0，不换版、不带 wheel）；
    # machine-b 无预装 -> 选最小的 lib-a 1.0.0。
    plan = resolve_bundle(
        house, _req(10_000_000, pre_a={"lib-a": "1.1.0"})
    )
    a = next(m for m in plan.machines if m.machine_id == "machine-a")
    b = next(m for m in plan.machines if m.machine_id == "machine-b")
    a_pins = {p.name: p for p in a.install}
    assert a_pins["lib-a"].reason == "preinstalled"
    assert a_pins["lib-a"].wheel == ""
    assert a_pins["lib-a"].bytes == 0
    b_pins = {p.name: p for p in b.install}
    assert b_pins["lib-a"].reason == "resolved"
    assert b_pins["lib-a"].version == "1.0.0"

    # 并集里 lib-a 只有 1.0.0 一个 wheel；总体积按文件长度求和且共享只算一份。
    assert "lib_a-1.0.0-py3-none-any.whl" in plan.wheels
    assert "lib_a-1.1.0-py3-none-any.whl" not in plan.wheels
    assert plan.total_bytes == sum(house.by_filename(f).size for f in plan.wheels)


def test_preinstalled_conflict_is_unsatisfiable(house: Wheelhouse) -> None:
    # lib-a 1.1.0 虽满足，但这里用 lib-b 预装 1.9.0，不满足 >=2.0 且不得换版。
    with pytest.raises(ResolutionError) as exc:
        resolve_bundle(house, _req(10_000_000, pre_a={"lib-b": "1.9.0"}))
    assert exc.value.error == "unsatisfiable"
    assert "lib-b" in exc.value.reason


def test_missing_dependency_is_unsatisfiable(house: Wheelhouse) -> None:
    req = BundleRequest(
        collector="broken-collector",
        collector_version="1.0.0",
        machines=[MachineSpec(machine_id="only", preinstalled={})],
        max_bytes=10_000_000,
    )
    with pytest.raises(ResolutionError) as exc:
        resolve_bundle(house, req)
    assert exc.value.error == "unsatisfiable"
    assert "ghost-pkg" in exc.value.reason


def test_over_limit_reports_minimum_feasible(house: Wheelhouse) -> None:
    plan_ok = resolve_bundle(house, _req(max_bytes=10_000_000))
    minimum = plan_ok.total_bytes
    with pytest.raises(ResolutionError) as exc:
        resolve_bundle(house, _req(max_bytes=minimum - 1))
    assert exc.value.error == "over_limit"
    assert exc.value.feasible_min_bytes == minimum
    assert exc.value.limit_bytes == minimum - 1


def test_preinstalled_collector_version_conflict(house: Wheelhouse) -> None:
    with pytest.raises(ResolutionError) as exc:
        resolve_bundle(
            house, _req(10_000_000, pre_a={"collector": "0.9.0"})
        )
    assert exc.value.error == "unsatisfiable"
    assert "采集器" in exc.value.reason


def test_name_normalization_underscore_vs_hyphen(house: Wheelhouse) -> None:
    # 预装名用下划线、依赖声明用连字符，PEP 503 规范化后应视为同一个包。
    plan = resolve_bundle(
        house, _req(10_000_000, pre_a={"lib_a": "1.1.0"})
    )
    a = next(m for m in plan.machines if m.machine_id == "machine-a")
    pin = next(p for p in a.install if p.name in {"lib-a", "lib_a"})
    assert pin.reason == "preinstalled" and pin.version == "1.1.0"
    assert "lib_a-1.1.0-py3-none-any.whl" not in plan.wheels


def test_api_plan_and_download(client: TestClient, house: Wheelhouse) -> None:
    body = {
        "collector": "collector",
        "collector_version": "1.0.0",
        "max_bytes": 10_000_000,
        "machines": [
            {"machine_id": "machine-a", "preinstalled": {"lib-a": "1.1.0"}},
            {"machine_id": "machine-b", "preinstalled": {}},
        ],
    }
    r = client.post("/bundle/plan", json=body)
    assert r.status_code == 200, r.text
    plan = r.json()
    assert plan["total_bytes"] == sum(
        house.by_filename(f).size for f in plan["wheels"]
    )

    r2 = client.post("/bundle/download", json=body)
    assert r2.status_code == 200
    assert r2.headers["content-type"] == "application/zip"
    assert int(r2.headers["x-bundle-total-bytes"]) == plan["total_bytes"]
    zf = zipfile.ZipFile(io.BytesIO(r2.content))
    names = set(zf.namelist())
    assert {"plan.json", "install_offline.sh"} <= names
    assert f"manifests/machine-a.json" in names
    for wheel in plan["wheels"]:
        assert f"wheels/{wheel}" in names
    # ZIP 内 wheel 与仓内文件逐字节一致（STORED，未二次压缩）。
    for wheel in plan["wheels"]:
        with open(os.path.join(WHEELHOUSE, wheel), "rb") as fh:
            assert zf.read(f"wheels/{wheel}") == fh.read()
    manifest = json.loads(zf.read("manifests/machine-a.json"))
    assert any(p["reason"] == "preinstalled" and p["name"] == "lib-a"
               for p in manifest["install"])


def test_api_over_limit_does_not_send_package(client: TestClient) -> None:
    body = {
        "collector": "collector",
        "collector_version": "1.0.0",
        "max_bytes": 10,
        "machines": [
            {"machine_id": "machine-a", "preinstalled": {}},
            {"machine_id": "machine-b", "preinstalled": {}},
        ],
    }
    r = client.post("/bundle/download", json=body)
    assert r.status_code == 422
    err = r.json()["detail"]
    assert err["error"] == "over_limit"
    assert err["feasible_min_bytes"] > 10
    assert r.headers["content-type"] != "application/zip"


def test_api_unsatisfiable(client: TestClient) -> None:
    body = {
        "collector": "collector",
        "collector_version": "1.0.0",
        "max_bytes": 10_000_000,
        "machines": [
            {"machine_id": "machine-a", "preinstalled": {"lib-b": "1.9.0"}},
            {"machine_id": "machine-b", "preinstalled": {}},
        ],
    }
    r = client.post("/bundle/plan", json=body)
    assert r.status_code == 422
    assert r.json()["detail"]["error"] == "unsatisfiable"


def test_health_and_wheels(client: TestClient) -> None:
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["wheel_count"] == 8
    r2 = client.get("/wheels")
    assert len(r2.json()["wheels"]) == 8
