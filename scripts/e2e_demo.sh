#!/usr/bin/env bash
# 端到端演示（不依赖 Docker，本机直跑）：
#   1. 启动 uvicorn 服务；
#   2. 调 /bundle/plan 与 /bundle/download，验证成功打包、超额拒绝、无解拒绝；
#   3. 建两个干净 venv 模拟两台工控机，用 ZIP 内 wheels/ 做真实离线安装。
# 用法： bash scripts/e2e_demo.sh <venv-python>
set -euo pipefail

PY="${1:?用法: bash scripts/e2e_demo.sh <带 pip 的 python，如 /tmp/testvenv/bin/python>}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
PORT=8011
BASE="http://127.0.0.1:${PORT}"

cleanup() {
  [ -n "${SERVER_PID:-}" ] && kill "${SERVER_PID}" 2>/dev/null || true
  rm -rf "${WORK}"
}
trap cleanup EXIT

echo "==> 1/6 启动服务，wheel 仓指向 tests/fixtures/wheelhouse"
WHEELHOUSE_DIR="${ROOT}/tests/fixtures/wheelhouse" \
  "${PY}" -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT}" \
  --app-dir "${ROOT}" >"${WORK}/server.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 50); do
  curl -sf "${BASE}/health" >/dev/null && break
  sleep 0.2
done
curl -s "${BASE}/health" | "${PY}" -m json.tool

echo "==> 2/6 正常规划（machine-a 预装 lib-a 1.1.0）"
curl -s -X POST "${BASE}/bundle/plan" \
  -H 'Content-Type: application/json' \
  -d @"${ROOT}/examples/request-success.json" | "${PY}" -m json.tool

echo "==> 3/6 下载 ZIP 并核对内容"
curl -s -X POST "${BASE}/bundle/download" \
  -H 'Content-Type: application/json' \
  -d @"${ROOT}/examples/request-success.json" \
  -D "${WORK}/headers.txt" -o "${WORK}/bundle.zip"
grep -i 'content-type\|x-bundle' "${WORK}/headers.txt"
(cd "${WORK}" && unzip -l bundle.zip)

echo "==> 4/6 超额拒绝（不发包）"
code=$(curl -s -o "${WORK}/over.json" -w '%{http_code}' -X POST \
  "${BASE}/bundle/download" -H 'Content-Type: application/json' \
  -d @"${ROOT}/examples/request-over-limit.json")
echo "HTTP ${code}"
"${PY}" -m json.tool "${WORK}/over.json"
[ "${code}" = "422" ]

echo "==> 5/6 无解拒绝（预装 lib-b 1.9.0 不满足 >=2.0）"
code=$(curl -s -o "${WORK}/unsat.json" -w '%{http_code}' -X POST \
  "${BASE}/bundle/plan" -H 'Content-Type: application/json' \
  -d @"${ROOT}/examples/request-unsatisfiable.json")
echo "HTTP ${code}"; "${PY}" -m json.tool "${WORK}/unsat.json"
[ "${code}" = "422" ]

echo "==> 6/6 两台干净 venv 模拟真实离线安装"
(cd "${WORK}" && unzip -q bundle.zip)
# 基础解释器可能缺 ensurepip（精简系统常见），用 --without-pip 建环境，
# 再复用引导好的 pip  wheel 离线装入 pip。
SYS_PY="$(command -v python3)"
"${SYS_PY}" -m venv --without-pip "${WORK}/venv-a"
"${SYS_PY}" -m venv --without-pip "${WORK}/venv-b"
PIP_WHEEL_DIR="$("${PY}" -c 'import pip, os; print(os.path.dirname(pip.__file__))')/../_vendor"
# 优先用 get-pip 引导；找不到时退回从已有 venv 拷贝 pip（仅演示环境）。
if [ -f /tmp/bootstrap/get-pip.py ]; then
  "${WORK}/venv-a/bin/python" -I /tmp/bootstrap/get-pip.py --quiet
  "${WORK}/venv-b/bin/python" -I /tmp/bootstrap/get-pip.py --quiet
else
  for site in "${WORK}/venv-a/lib/python"*/site-packages "${WORK}/venv-b/lib/python"*/site-packages; do
    "${PY}" -m pip install --quiet --target "${site}" pip
  done
fi
# 模拟 machine-a 现场预装 lib-a 1.1.0：预装包不进 bundle，因此这里从
# 完整 wheel 仓（而非解压后的 bundle）离线预装。
"${WORK}/venv-a/bin/python" -m pip install --quiet --no-index \
  --find-links "${ROOT}/tests/fixtures/wheelhouse" lib-a==1.1.0
# 两台机器各自执行随包脚本
bash "${WORK}/install_offline.sh" machine-a "${WORK}/venv-a/bin/python"
bash "${WORK}/install_offline.sh" machine-b "${WORK}/venv-b/bin/python"
echo "--- machine-a 实际安装结果 ---"
"${WORK}/venv-a/bin/python" -m pip list --format=freeze | grep -Ei 'collector|lib' | sort
echo "--- machine-b 实际安装结果 ---"
"${WORK}/venv-b/bin/python" -m pip list --format=freeze | grep -Ei 'collector|lib' | sort
# 验证采集器可导入且版本正确
"${WORK}/venv-a/bin/python" -I -c "import collector; print('machine-a collector', collector.__version__)"
"${WORK}/venv-b/bin/python" -I -c "import collector; print('machine-b collector', collector.__version__)"
# 验证离线约束：断网源安装（--no-index）对不存在版本必须失败
if "${WORK}/venv-b/bin/python" -m pip install --no-index --find-links "${WORK}/wheels" 'ghost-pkg==9.9' 2>/dev/null; then
  echo "ERROR: 离线仓里不应存在 ghost-pkg" >&2; exit 1
fi
echo "==> 全部演示通过，临时目录: ${WORK}"
