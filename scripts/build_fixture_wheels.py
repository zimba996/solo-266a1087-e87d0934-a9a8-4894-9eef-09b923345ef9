"""生成测试用本地 wheel 仓（纯 Python wheel）。

在仓库根目录执行：
    python -I scripts/build_fixture_wheels.py tests/fixtures/wheelhouse

生成的包（依赖只写包名+版本条件，无 extras / 环境标记）：
  collector 1.0.0      -> lib-a>=1.0,<2.0, lib-b>=2.0
  lib-a 1.0.0 / 1.1.0  -> 无依赖
  lib-b 2.0.0          -> lib-c>=1.0
  lib-b 2.1.0          -> lib-c>=1.2
  lib-c 1.0.0 / 1.2.0  -> 无依赖
  broken-collector 1.0.0 -> ghost-pkg==9.9（仓里没有，用于无解测试）
不同版本通过内置填充字节制造可区分的文件长度。
"""
from __future__ import annotations

import os
import random
import shutil
import subprocess
import sys
import tempfile

# (发行名, 版本, 依赖列表, 填充字节数)
PACKAGES = [
    ("collector", "1.0.0", ["lib-a>=1.0,<2.0", "lib-b>=2.0"], 4096),
    ("lib_a", "1.0.0", [], 10 * 1024),
    ("lib_a", "1.1.0", [], 30 * 1024),
    ("lib_b", "2.0.0", ["lib-c>=1.0"], 20 * 1024),
    ("lib_b", "2.1.0", ["lib-c>=1.2"], 60 * 1024),
    ("lib_c", "1.0.0", [], 8 * 1024),
    ("lib_c", "1.2.0", [], 16 * 1024),
    ("broken_collector", "1.0.0", ["ghost-pkg==9.9"], 1024),
]


def _pkg_dir_name(dist: str) -> str:
    return dist.replace("-", "_")


def build_one(work: str, dist: str, version: str, requires: list[str],
              pad: int) -> None:
    pkg_name = _pkg_dir_name(dist)
    root = os.path.join(work, f"{dist}-{version}")
    os.makedirs(os.path.join(root, pkg_name))
    with open(os.path.join(root, pkg_name, "__init__.py"), "w", encoding="utf-8") as fh:
        fh.write(f'__version__ = "{version}"\n')
    # 不可压缩的随机载荷，制造可区分的 wheel 打包前长度。
    rng = random.Random(f"{dist}-{version}")
    with open(os.path.join(root, pkg_name, "payload.bin"), "wb") as fh:
        fh.write(rng.randbytes(pad))
    requires_dist = "[" + ", ".join(f'"{r}"' for r in requires) + "]"
    with open(os.path.join(root, "pyproject.toml"), "w", encoding="utf-8") as fh:
        fh.write(
            "[build-system]\n"
            'requires = ["setuptools", "wheel"]\n'
            "build-backend = \"setuptools.build_meta\"\n"
            "[project]\n"
            f'name = "{dist.replace("_", "-")}"\n'
            f'version = "{version}"\n'
            "requires-python = \">=3.8\"\n"
            f"dependencies = {requires_dist}\n"
            "[tool.setuptools.package-data]\n"
            f'{pkg_name} = ["payload.bin"]\n'
        )
    subprocess.run(
        [sys.executable, "-m", "pip", "wheel", ".", "--no-deps",
         "-w", os.path.join(work, "out")],
        cwd=root, check=True,
        stdout=subprocess.DEVNULL,
    )


def main(target: str) -> None:
    if os.path.exists(target):
        shutil.rmtree(target)
    os.makedirs(target)
    with tempfile.TemporaryDirectory() as work:
        for dist, version, requires, pad in PACKAGES:
            build_one(work, dist, version, requires, pad)
        for name in sorted(os.listdir(os.path.join(work, "out"))):
            if name.endswith(".whl"):
                shutil.copy2(os.path.join(work, "out", name),
                             os.path.join(target, name))
    print(f"wheel 仓已生成: {target}")
    for name in sorted(os.listdir(target)):
        print(f"  {os.path.getsize(os.path.join(target, name)):>8}  {name}")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "tests/fixtures/wheelhouse")
