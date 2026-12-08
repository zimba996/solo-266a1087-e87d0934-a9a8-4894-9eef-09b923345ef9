"""把求解结果打成现场可直接离线安装的 ZIP。

ZIP 内布局：
  wheels/                  去重后的 wheel 并集（同一 wheel 只存一份）
  manifests/<machine>.json 各机固定版本安装清单
  install_offline.sh       现场一键安装脚本（用 zip 所在目录的 wheel 仓）
  plan.json                完整方案（体积、并集、清单）
wheel 已压缩过，ZIP 条目用 ZIP_STORED 不重复压缩。
"""
from __future__ import annotations

import io
import json
import zipfile
from typing import Tuple

from .models import BundlePlan
from .wheelhouse import Wheelhouse


class BundleConsistencyError(Exception):
    """ZIP 实际内容与方案不一致（快照被动过或索引缺条目）。"""

_INSTALL_SH = """\
#!/usr/bin/env bash
# 离线安装脚本：在每台工控机上执行
#   ./install_offline.sh <machine_id> [python解释器]
# 脚本只使用本目录 wheels/ 下的文件，不访问任何网络源。
set -euo pipefail

MACHINE_ID="${1:?用法: ./install_offline.sh <machine_id> [python]}"
PYTHON="${2:-python3}"
DIR="$(cd "$(dirname "$0")" && pwd)"
MANIFEST="$DIR/manifests/${MACHINE_ID}.json"

[ -f "$MANIFEST" ] || { echo "找不到清单 $MANIFEST" >&2; exit 2; }

mapfile -t WHEELS < <("$PYTHON" - "$MANIFEST" <<'PYEOF'
import json, os, sys
with open(sys.argv[1], encoding="utf-8") as fh:
    plan = json.load(fh)
base = os.path.join(os.path.dirname(sys.argv[1]), os.pardir, "wheels")
for pin in plan["install"]:
    if pin["reason"] == "resolved" and pin["wheel"]:
        print(os.path.normpath(os.path.join(base, pin["wheel"])))
PYEOF
)

if [ "${#WHEELS[@]}" -eq 0 ]; then
    echo "本机所有依赖均已预装，无需安装 wheel。"
    exit 0
fi

"$PYTHON" -m pip install --no-index --find-links "$DIR/wheels" "${WHEELS[@]}"
echo "机器 ${MACHINE_ID} 离线安装完成。"
"""


def build_bundle_zip(house: Wheelhouse, plan: BundlePlan) -> Tuple[bytes, str]:
    """返回 (zip 字节, zip 文件名)。

    只使用 ``house`` 这份快照里的字节：不再回读磁盘，因此求解结果、
    ``total_bytes``、逐机清单与 ZIP 内文件必然来自同一个仓状态。
    写完后再核对 ZIP 内 wheel 的实际长度之和等于 ``plan.total_bytes``。
    """
    buf = io.BytesIO()
    wheel_bytes_total = 0
    with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_STORED) as zf:
        for filename in plan.wheels:
            wheel = house.by_filename(filename)
            if wheel is None:
                raise BundleConsistencyError(
                    f"方案中的 wheel 不在本次快照内: {filename}"
                )
            zf.writestr(f"wheels/{filename}", wheel.data)
            wheel_bytes_total += wheel.size

        plan_dict = plan.model_dump()
        zf.writestr("plan.json", json.dumps(plan_dict, ensure_ascii=False, indent=2))

        for machine in plan.machines:
            zf.writestr(
                f"manifests/{machine.machine_id}.json",
                json.dumps(machine.model_dump(), ensure_ascii=False, indent=2),
            )

        script = _INSTALL_SH
        info = zipfile.ZipInfo("install_offline.sh")
        info.external_attr = 0o755 << 16  # 可执行位
        zf.writestr(info, script)

    if wheel_bytes_total != plan.total_bytes:
        raise BundleConsistencyError(
            f"ZIP 内 wheel 实际长度合计 {wheel_bytes_total} 与方案 {plan.total_bytes} 不一致"
        )

    zip_name = (
        f"{plan.collector}-{plan.collector_version}-offline-bundle.zip"
    )
    return buf.getvalue(), zip_name
