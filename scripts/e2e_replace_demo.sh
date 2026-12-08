#!/usr/bin/env bash
# 一致性演示（真实 uvicorn + 宿主机原子替换同名 wheel）：
#   1. 复制测试仓到临时目录，服务指向副本；
#   2. 基线请求：lib-b 2.0.0 依赖 lib-c>=1.0，最小解选 lib-c 1.0.0；
#   3. 等长原子替换 lib-b 2.0.0（依赖收紧为 lib-c>=1.2，文件长度不变），
#      新请求必须按新仓选 lib-c 1.2.0；
#   4. /bundle/download：响应头字节数必须等于 ZIP 内 wheel 实际长度之和；
#   5. 持续换包期间并发请求：每个响应要么是自洽 ZIP，要么是 503
#      wheelhouse_unstable（绝不发不一致的包）；停止换包后重试成功。
# 用法： bash scripts/e2e_replace_demo.sh <带依赖的 python>
set -euo pipefail

PY="${1:?用法: bash scripts/e2e_replace_demo.sh <python>}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
WORK="$(mktemp -d)"
PORT="${PORT:-8012}"
BASE="http://127.0.0.1:${PORT}"
HOUSE="${WORK}/wheelhouse"
mkdir -p "${HOUSE}"
cp "${ROOT}"/tests/fixtures/wheelhouse/*.whl "${HOUSE}/"

cleanup() {
  [ -n "${SERVER_PID:-}" ] && kill "${SERVER_PID}" 2>/dev/null || true
  rm -rf "${WORK}"
}
trap cleanup EXIT

echo "==> 1/5 启动服务，wheel 仓指向临时副本"
WHEELHOUSE_DIR="${HOUSE}" \
  "${PY}" -m uvicorn app.main:app --host 127.0.0.1 --port "${PORT}" \
  --app-dir "${ROOT}" >"${WORK}/server.log" 2>&1 &
SERVER_PID=$!
for _ in $(seq 1 50); do
  curl -sf "${BASE}/health" >/dev/null && break
  sleep 0.2
done
curl -sf "${BASE}/health" >/dev/null || { cat "${WORK}/server.log"; exit 1; }

REQUEST_BODY='{"collector":"collector","collector_version":"1.0.0","max_bytes":200000,
  "machines":[{"machine_id":"machine-a","preinstalled":{"lib-b":"2.0.0"}},
              {"machine_id":"machine-b","preinstalled":{}}]}'

echo "==> 2/5 基线规划"
curl -s -X POST "${BASE}/bundle/plan" -H 'Content-Type: application/json' \
  -d "${REQUEST_BODY}" -o "${WORK}/plan-before.json"
"${PY}" - "${WORK}/plan-before.json" <<'PYEOF'
import json, sys
plan = json.load(open(sys.argv[1]))
assert "lib_c-1.0.0-py3-none-any.whl" in plan["wheels"], plan["wheels"]
print("baseline wheels:", plan["wheels"])
PYEOF

echo "==> 3/5 等长原子替换 lib-b 2.0.0（依赖 lib-c>=1.2）"
"${PY}" - "${HOUSE}" <<'PYEOF'
import io, os, sys, zipfile
house = sys.argv[1]
target = os.path.join(house, "lib_b-2.0.0-py3-none-any.whl")
old_size = os.path.getsize(target)
name, version = "lib-b", "2.0.0"

def build(payload_len):
    mod = name.replace("-", "_")
    meta = (f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
            "Requires-Dist: lib-c>=1.2\n")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_STORED) as zf:
        zf.writestr(f"{mod}/__init__.py", "MARKER = 'SWAPPED'\n")
        zf.writestr(f"{mod}-{version}.dist-info/METADATA", meta)
        zf.writestr(f"{mod}-{version}.dist-info/WHEEL",
                    "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
        zf.writestr(f"{mod}/payload.bin", b"x" * payload_len)
    return buf.getvalue()

overhead = len(build(0))
data = build(old_size - overhead)
assert len(data) == old_size, (len(data), old_size)
staged = target + ".staged"
open(staged, "wb").write(data)
os.replace(staged, target)
print(f"atomic replace done: {target} ({old_size} bytes, deps lib-c>=1.2)")
PYEOF

echo "==> 4/5 换包后的新请求按新仓求解并下载"
curl -s -X POST "${BASE}/bundle/plan" -H 'Content-Type: application/json' \
  -d "${REQUEST_BODY}" -o "${WORK}/plan-after.json"
curl -s -X POST "${BASE}/bundle/download" -H 'Content-Type: application/json' \
  -d "${REQUEST_BODY}" -D "${WORK}/headers.txt" -o "${WORK}/bundle.zip"
grep -i 'x-bundle' "${WORK}/headers.txt"
"${PY}" - "${WORK}/plan-after.json" "${WORK}/bundle.zip" <<'PYEOF'
import json, sys, zipfile
plan = json.load(open(sys.argv[1]))
zf = zipfile.ZipFile(sys.argv[2])
assert "lib_c-1.2.0-py3-none-any.whl" in plan["wheels"], plan["wheels"]
assert "lib_c-1.0.0-py3-none-any.whl" not in plan["wheels"]
actual = sum(zf.getinfo(f"wheels/{n}").file_size for n in plan["wheels"])
assert actual == plan["total_bytes"], (actual, plan["total_bytes"])
assert b"SWAPPED" in zf.read("wheels/lib_b-2.0.0-py3-none-any.whl")
print("new plan wheels:", plan["wheels"])
print("header/plan/ZIP bytes all equal:", actual)
PYEOF

echo "==> 5/5 持续换包期间并发请求：只允许自洽 ZIP 或 503 可重试"
(
  for i in $(seq 1 40); do
    cp -p "${HOUSE}/lib_b-2.0.0-py3-none-any.whl" "${WORK}/A.whl"
    cp -p "${WORK}/A.whl" "${HOUSE}/lib_b-2.0.0-py3-none-any.whl.staged"
    mv "${HOUSE}/lib_b-2.0.0-py3-none-any.whl.staged" \
       "${HOUSE}/lib_b-2.0.0-py3-none-any.whl"
    sleep 0.02
  done
) &
CHURN=$!
ok=0; retry=0; bad=0
for i in $(seq 1 25); do
  code=$(curl -s -o "${WORK}/resp.bin" -w '%{http_code}' -D "${WORK}/h.txt" \
    -X POST "${BASE}/bundle/download" -H 'Content-Type: application/json' \
    -d "${REQUEST_BODY}")
  if [ "${code}" = "200" ]; then
    if "${PY}" - "${WORK}/h.txt" "${WORK}/resp.bin" <<'PYEOF'
import sys, zipfile
headers = {}
for line in open(sys.argv[1]):
    if ":" in line:
        k, v = line.split(":", 1)
        headers[k.strip().lower()] = v.strip()
zf = zipfile.ZipFile(sys.argv[2])
wheels = [n for n in zf.namelist() if n.startswith("wheels/")]
actual = sum(zf.getinfo(n).file_size for n in wheels)
assert actual == int(headers["x-bundle-total-bytes"]), (actual, headers)
assert len(wheels) == int(headers["x-bundle-wheel-count"])
PYEOF
    then ok=$((ok+1)); else bad=$((bad+1)); fi
  elif [ "${code}" = "503" ]; then
    grep -q 'wheelhouse_unstable' "${WORK}/resp.bin" && retry=$((retry+1)) || bad=$((bad+1))
  else
    bad=$((bad+1))
  fi
done
wait "${CHURN}" 2>/dev/null || true
echo "自洽 ZIP: ${ok}，503 可重试: ${retry}，不一致/异常: ${bad}"
[ "${bad}" -eq 0 ] || { echo "ERROR: 出现不一致响应" >&2; exit 1; }

echo "==> 停止换包后重试原请求"
for attempt in $(seq 1 5); do
  code=$(curl -s -o "${WORK}/final.json" -w '%{http_code}' \
    -X POST "${BASE}/bundle/plan" -H 'Content-Type: application/json' \
    -d "${REQUEST_BODY}")
  [ "${code}" = "200" ] && break
  sleep 0.5
done
echo "final HTTP ${code}"
"${PY}" - "${WORK}/final.json" <<'PYEOF'
import json, sys
plan = json.load(open(sys.argv[1]))
assert "lib_c-1.2.0-py3-none-any.whl" in plan["wheels"]
print("retry succeeded, wheels:", plan["wheels"])
PYEOF

echo "==> 全部一致性演示通过"
