# 离线采集器打包服务（FastAPI）

两台离线工控机更新同一个 Python 采集器时，值班员只带**一份**安装包。
本服务读取本地小型纯 Python wheel 仓，按请求里的：

* 同一个采集器版本；
* 两台机器各自的预装包（无依赖、不得换版）；
* 可携带的 wheel 总字节上限；

求解出一份**去重的 wheel 并集**，返回 ZIP、wheel 总字节数和各机的固定版本安装清单。
依赖无解，或所有可装组合都超额时，返回结构化错误，**不发任何包**。

## 约束与语义

1. 两台机器安装**同一采集器版本**，但可以选**不同的依赖版本**。
2. 预装包不换版：预装版本满足条件则复用、不带 wheel；不满足直接判无解。
3. 同一 wheel 两台共用时只带一份；`total_bytes` 按**打包前文件长度**对并集求和。
4. 仓内均为纯 Python wheel 且兼容现场 Python，不做解释器/ABI/平台标签过滤。
5. 依赖只含包名 + PEP 440 版本条件（无 extras、无环境标记）。
6. 求解目标：在全部可行组合中选择 **wheel 并集体积最小** 的方案。
7. 单台机器可行解枚举上限 `MAX_SOLUTIONS_PER_MACHINE=5000`，防止异常仓组合爆炸。

## 一致性语义（宿主机原子替换同名 wheel）

wheel 仓可能被运维用「临时文件 + `os.replace`」的方式原子替换同名 wheel
（等长替换也会发生）。服务按以下规则保证不会把新旧状态混进同一份包：

* **每个请求一份不可变快照**：请求开始时扫描仓库指纹（文件名、长度、
  纳秒 mtime/ctime、inode、device），把命中 wheel 的元数据和**完整字节**
  读进内存。求解、限额核算、逐机清单和 ZIP 只用这份快照，不再在打包时
  回读磁盘。
* **载入前后指纹校验**：读取期间任意 wheel 增删/替换都会使整份快照作废
  并指数退避重试（默认 6 次）。原子替换换 inode，等长换包同样能识别。
* **缓存按指纹校验**：同名 wheel 变化（含等长替换）后，下次请求一定重新
  载入并按新仓求解，不会沿用旧索引。
* **打包后自检**：ZIP 写完后核对 wheel 条目实际长度之和等于
  方案 `total_bytes`，下载响应头 `X-Bundle-Total-Bytes` 与之相同。
* **无法取得一致快照**：返回 `503` + `Retry-After: 1`，`detail.error` 为
  `wheelhouse_unstable`，**不发 ZIP**。仓库稳定后**重试原请求即可**，
  届时按新仓判定。

因此换包与请求交错时，响应要么对应换包前、要么对应换包后的**同一个完整
仓状态**；不会出现「清单/字节数按旧文件、ZIP 里却是新文件」。

## 目录结构

```
app/
  main.py        FastAPI 入口（/health /wheels /bundle/plan /bundle/download）
  models.py      请求/响应模型
  wheelhouse.py  wheel 仓一致快照扫描与 METADATA 索引
  resolver.py    回溯依赖求解 + 双机最小并集选择
  packaging.py   ZIP 打包（wheels/、manifests/、plan.json、install_offline.sh）
tests/           pytest 用例（含原子替换一致性回归）与测试 wheel 仓
scripts/         测试仓生成脚本、两个端到端演示脚本
examples/        成功/超额/无解三个请求样例
docker-compose.yml / Dockerfile / requirements.txt
```

## 用 Docker Compose 启动

```bash
docker compose up --build -d
curl -s http://127.0.0.1:8000/health
```

`docker-compose.yml` 把宿主机 wheel 仓**只读**挂载到容器 `/data/wheelhouse`
（默认指向 `tests/fixtures/wheelhouse`，生产换成真实仓目录并修改
`WHEELHOUSE_DIR` 与挂载路径即可）。

不用 Docker 时：

```bash
pip install -r requirements.txt
WHEELHOUSE_DIR=./tests/fixtures/wheelhouse \
  uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## API

### `GET /health` / `GET /wheels`

健康检查；列出仓内 wheel 的名字、版本、打包前长度、sha256 与依赖（数据
来自当前快照）。

### `POST /bundle/plan`（只规划，不发包）

请求体见 `examples/request-success.json`：

```json
{
  "collector": "collector",
  "collector_version": "1.0.0",
  "max_bytes": 200000,
  "machines": [
    {"machine_id": "machine-a", "preinstalled": {"lib-a": "1.1.0"}},
    {"machine_id": "machine-b", "preinstalled": {}}
  ]
}
```

响应含 `wheels`（去重并集）、`total_bytes`（打包前长度合计）和每台机器的
`install` 固定版本清单（`reason` 区分 `resolved` 与 `preinstalled`，
采集器固定排第一）。

### `POST /bundle/download`（成功返回 ZIP，失败不发包）

成功：`application/zip`，响应头 `X-Bundle-Total-Bytes`、`X-Bundle-Wheel-Count`。
ZIP 内布局：

```
wheels/<name>.whl            去重后的 wheel（ZIP_STORED，不二次压缩，逐字节等同仓内文件）
manifests/<machine>.json     各机固定版本清单
plan.json                    完整方案
install_offline.sh           现场一键离线安装脚本（可执行位已设置）
```

### 错误（HTTP 422/400/503，`detail` 内结构化）

| error | 触发条件 | 关键字段 |
| --- | --- | --- |
| `unsatisfiable` | 预装版本冲突、仓内无满足条件的 wheel 等 | `reason`/`detail` 指明包与条件 |
| `over_limit` | 最小可行并集仍超 `max_bytes` | `feasible_min_bytes`、`limit_bytes` |
| `collector_not_found` / `invalid_*` / `unsupported_requirement` | 请求或仓数据问题 | `reason` |
| `wheelhouse_unstable` | 仓在请求期间持续变化，取不到一致快照 | 503 + `Retry-After`；**不发 ZIP**，稳定后重试原请求 |

## 可运行示例

三个请求样例在 `examples/`；直接用 curl 调用：

```bash
curl -s -X POST http://127.0.0.1:8000/bundle/plan \
  -H 'Content-Type: application/json' \
  -d @examples/request-success.json | python3 -m json.tool

curl -s -X POST http://127.0.0.1:8000/bundle/download \
  -H 'Content-Type: application/json' \
  -d @examples/request-success.json -D headers.txt -o bundle.zip
grep -i 'x-bundle' headers.txt   # 总字节数 = ZIP 内 wheels/ 实际长度之和
```

## 离线安装示例

```bash
curl -s -X POST http://127.0.0.1:8000/bundle/download \
  -H 'Content-Type: application/json' \
  -d @examples/request-success.json -o bundle.zip
unzip bundle.zip -d bundle
cd bundle
# 每台工控机各执行一次，全程 --no-index，不访问网络
./install_offline.sh machine-a python3
./install_offline.sh machine-b python3
```

脚本只把清单里 `reason=resolved` 的 wheel 以绝对路径交给
`pip install --no-index --find-links wheels/ ...`；预装包不出现在安装参数中，
因此现场版本不会被改动。

## 重建测试仓与跑测试

```bash
# 生成测试 wheel 仓（含不可压缩载荷，制造可区分的文件长度）
python -I scripts/build_fixture_wheels.py tests/fixtures/wheelhouse
# 单元/API 测试
python -I -m pytest tests/ -q
# 端到端：真实 uvicorn + 三种响应 + 两个干净 venv 真实离线安装
bash scripts/e2e_demo.sh /path/to/venv/bin/python
# 一致性：真实 uvicorn + 等长原子替换 + 持续换包并发 + 重试
bash scripts/e2e_replace_demo.sh /path/to/venv/bin/python
```

## 剩余事项 / 边界

* 依赖按题意只支持“包名 + 版本条件”；带环境标记或 extras 的依赖会返回
  `unsupported_requirement`，需要时再扩展标记求值。
* 求解采用全量回溯枚举（单机上限 5000 解），面向“小型 wheel 仓、两台机器”；
  仓规模显著增大时应改为带记忆化/剪枝的求解器。
* 未做鉴权与并发写保护：服务定位为内网只读工具，wheel 仓以只读方式挂载。
  读取侧已保证快照一致；快照在内存中保留完整 wheel 字节，仓很大时内存
  占用会随之增长。
