"""宿主机原子替换同名 wheel 的一致性回归测试。

覆盖：
* 等长原子替换后，新请求按新仓求解；
* 求解结束后、打包前换包：ZIP/清单/响应头字节数仍对应同一完整快照；
* 仓库持续变化取不到一致快照：返回可重试错误且不发 ZIP；
* 仓库稳定后直接重试原请求，按新仓判定；
* 载入期间换包会被指纹校验发现并整体重试。
"""
from __future__ import annotations

import io
import os
import shutil
import zipfile

import pytest
from fastapi.testclient import TestClient

import app.main as main
from app.models import BundleRequest
from app.packaging import build_bundle_zip
from app.resolver import resolve_bundle
from app.wheelhouse import Wheelhouse, WheelhouseUnstable, _ScanRace

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(REPO_ROOT, "tests", "fixtures", "wheelhouse")


def _wheel_bytes(name: str, version: str, requires: list[str],
                 payload_len: int, marker: str) -> bytes:
    """生成最小纯 Python wheel 的字节；marker 写进包体便于核对内容。"""
    mod = name.replace("-", "_")
    meta = (
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        + "".join(f"Requires-Dist: {r}\n" for r in requires)
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(f"{mod}/__init__.py", f"MARKER = {marker!r}\n")
        zf.writestr(f"{mod}-{version}.dist-info/METADATA", meta)
        zf.writestr(
            f"{mod}-{version}.dist-info/WHEEL",
            "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
        zf.writestr(f"{mod}/payload.bin", b"x" * payload_len)
    return buf.getvalue()


def _build_wheel(name: str, version: str, requires: list[str], marker: str,
                 exact_size: int) -> bytes:
    """生成指定**精确**字节长度的 wheel（通过调整载荷长度）。"""
    overhead = len(_wheel_bytes(name, version, requires, 0, marker))
    assert exact_size >= overhead, (exact_size, overhead)
    data = _wheel_bytes(name, version, requires, exact_size - overhead, marker)
    assert len(data) == exact_size
    return data


def _atomic_replace(path: str, data: bytes) -> None:
    """模拟宿主机原子替换：同目录临时文件 + os.replace。"""
    staged = path + ".staged"
    with open(staged, "wb") as fh:
        fh.write(data)
    os.replace(staged, path)


@pytest.fixture()
def repo(tmp_path) -> str:
    dst = str(tmp_path / "wheelhouse")
    shutil.copytree(FIXTURE, dst)
    return dst


@pytest.fixture()
def client(monkeypatch, repo) -> TestClient:
    monkeypatch.setenv("WHEELHOUSE_DIR", repo)
    main._house = None
    return TestClient(main.app)


def _base_body(machines) -> dict:
    return {
        "collector": "collector",
        "collector_version": "1.0.0",
        "max_bytes": 10_000_000,
        "machines": machines,
    }


def _zip_wheel_sum(resp) -> int:
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    return sum(
        zf.getinfo(n).file_size for n in zf.namelist() if n.startswith("wheels/")
    )


def test_equal_length_replacement_is_visible_to_next_request(client, repo):
    """等长原子替换 lib-b 2.0.0：新请求按新仓选 lib-c 1.2.0。"""
    target = os.path.join(repo, "lib_b-2.0.0-py3-none-any.whl")
    old_size = os.path.getsize(target)
    body = _base_body(
        [
            {"machine_id": "machine-a", "preinstalled": {"lib-b": "2.0.0"}},
            {"machine_id": "machine-b", "preinstalled": {}},
        ]
    )

    r1 = client.post("/bundle/plan", json=body)
    assert r1.status_code == 200, r1.text
    assert "lib_c-1.0.0-py3-none-any.whl" in r1.json()["wheels"]

    # 等长替换：依赖从 lib-c>=1.0 收紧为 >=1.2。
    _atomic_replace(target, _build_wheel("lib-b", "2.0.0", ["lib-c>=1.2"],
                                         "NEW", old_size))
    assert os.path.getsize(target) == old_size

    r2 = client.post("/bundle/plan", json=body)
    assert r2.status_code == 200, r2.text
    plan = r2.json()
    assert "lib_c-1.2.0-py3-none-any.whl" in plan["wheels"]
    assert "lib_c-1.0.0-py3-none-any.whl" not in plan["wheels"]
    fresh = Wheelhouse.load(repo)
    assert plan["total_bytes"] == sum(
        fresh.by_filename(f).size for f in plan["wheels"]
    )

    # 下载内容也来自新仓：lib-b 条目是替换后的字节。
    r3 = client.post("/bundle/download", json=body)
    assert r3.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(r3.content))
    assert b"NEW" in zf.read("wheels/lib_b-2.0.0-py3-none-any.whl")
    assert int(r3.headers["x-bundle-total-bytes"]) == _zip_wheel_sum(r3)


def test_replacement_between_plan_and_packaging_keeps_one_snapshot(client, repo):
    """求解结束后、打包前换包：响应仍对应同一完整快照。"""
    body = _base_body(
        [
            {"machine_id": "machine-a", "preinstalled": {}},
            {"machine_id": "machine-b", "preinstalled": {}},
        ]
    )
    plan = client.post("/bundle/plan", json=body).json()
    house = main._house  # 本轮快照
    old_lib_c = house.by_filename("lib_c-1.0.0-py3-none-any.whl")
    assert old_lib_c is not None

    # 打包前等长原子替换 lib-c 1.0.0。
    target = os.path.join(repo, "lib_c-1.0.0-py3-none-any.whl")
    _atomic_replace(target, _build_wheel("lib-c", "1.0.0", [], "REPLACED",
                                         old_lib_c.size))

    # 显式持有旧快照去打包：ZIP 仍是旧字节，头字节数等于 ZIP 实际长度。
    old_plan = resolve_bundle(house, BundleRequest(**body))
    data, _ = build_bundle_zip(house, old_plan)
    zf = zipfile.ZipFile(io.BytesIO(data))
    assert zf.read("wheels/lib_c-1.0.0-py3-none-any.whl") == old_lib_c.data
    assert sum(zf.getinfo(f"wheels/{n}").file_size for n in old_plan.wheels) == \
        old_plan.total_bytes

    # 换包完成后发起的新 download 请求：按新仓重新求解，不沿用旧方案。
    dl = client.post("/bundle/download", json=body)
    assert dl.status_code == 200, dl.text
    fresh_plan = client.post("/bundle/plan", json=body).json()
    assert int(dl.headers["x-bundle-total-bytes"]) == _zip_wheel_sum(dl) == \
        fresh_plan["total_bytes"]
    zf2 = zipfile.ZipFile(io.BytesIO(dl.content))
    if "lib_c-1.0.0-py3-none-any.whl" in fresh_plan["wheels"]:
        assert b"REPLACED" in zf2.read("wheels/lib_c-1.0.0-py3-none-any.whl")


def test_unstable_repository_returns_retryable_and_no_zip(monkeypatch, client):
    """仓库持续变化取不到一致快照：503 + 可重试，不发 ZIP。"""
    body = _base_body([{"machine_id": "machine-a", "preinstalled": {}}])

    def always_unstable(cls, *args, **kwargs):
        raise WheelhouseUnstable("模拟持续换包")

    monkeypatch.setattr(Wheelhouse, "load", classmethod(always_unstable))
    for endpoint in ("/bundle/plan", "/bundle/download"):
        r = client.post(endpoint, json=body)
        assert r.status_code == 503
        assert r.headers["content-type"] != "application/zip"
        assert r.headers["retry-after"] == "1"
        err = r.json()["detail"]
        assert err["error"] == "wheelhouse_unstable"


def test_load_races_are_retried_then_succeed(monkeypatch, repo):
    """读取过程中出现替换 -> 整体重试；仓库稳定后成功。"""
    calls = {"n": 0}
    real_load_once = Wheelhouse._load_once.__func__

    def flaky_load_once(cls, directory):
        calls["n"] += 1
        if calls["n"] == 1:
            raise _ScanRace("模拟读取期间换包")
        return real_load_once(cls, directory)

    monkeypatch.setattr(Wheelhouse, "_load_once", classmethod(flaky_load_once))
    house = Wheelhouse.load(repo)
    assert calls["n"] == 2
    assert house.fingerprint == Wheelhouse.fingerprint_for(repo)


def test_retry_after_repo_stabilizes_uses_new_repo(monkeypatch, client, repo):
    """稳定后直接重试原请求，按新仓判定。"""
    body = _base_body(
        [
            {"machine_id": "machine-a", "preinstalled": {"lib-b": "2.0.0"}},
            {"machine_id": "machine-b", "preinstalled": {}},
        ]
    )

    state = {"unstable": True}
    real_load = Wheelhouse.load.__func__

    def maybe_unstable(cls, *args, **kwargs):
        if state["unstable"]:
            raise WheelhouseUnstable("仓库正在换包")
        return real_load(cls, *args, **kwargs)

    # 第一次：仓库正在变化，返回可重试错误。
    monkeypatch.setattr(Wheelhouse, "load", classmethod(maybe_unstable))
    r1 = client.post("/bundle/plan", json=body)
    assert r1.status_code == 503
    assert r1.json()["detail"]["error"] == "wheelhouse_unstable"

    # 换包完成。
    target = os.path.join(repo, "lib_b-2.0.0-py3-none-any.whl")
    _atomic_replace(target, _build_wheel("lib-b", "2.0.0", ["lib-c>=1.2"],
                                         "STABLE-NEW", os.path.getsize(target)))

    # 仓库稳定后直接重试原请求。
    state["unstable"] = False
    main._house = None
    r2 = client.post("/bundle/plan", json=body)
    assert r2.status_code == 200, r2.text
    plan = r2.json()
    assert "lib_c-1.2.0-py3-none-any.whl" in plan["wheels"]
    fresh = Wheelhouse.load(repo)
    assert plan["total_bytes"] == sum(
        fresh.by_filename(f).size for f in plan["wheels"]
    )


def test_plan_bytes_equal_zip_contents_with_preinstalled(client):
    """清单/头字节数/ZIP 实际长度三者一致（原有用例的加强版）。"""
    body = _base_body(
        [
            {"machine_id": "machine-a", "preinstalled": {"lib-a": "1.1.0"}},
            {"machine_id": "machine-b", "preinstalled": {}},
        ]
    )
    plan = client.post("/bundle/plan", json=body).json()
    dl = client.post("/bundle/download", json=body)
    assert dl.status_code == 200
    assert int(dl.headers["x-bundle-total-bytes"]) == plan["total_bytes"]
    assert int(dl.headers["x-bundle-wheel-count"]) == len(plan["wheels"])
    assert _zip_wheel_sum(dl) == plan["total_bytes"]
