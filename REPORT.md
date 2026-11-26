# 收尾核对报告（实现 / 实测 / 未完成）

日期：2026-11-26 ｜ 分支：`main` ｜ 初始提交：`8afc1e2`（空树，全部内容为本次新增，**未创建新的 git commit**）

---

## 一、需求对照与已实现功能

| # | 要求 | 实现方式 | 证据 |
|---|---|---|---|
| 1 | 单进程 FastAPI 演练服务 | 一个 FastAPI app + 进程内 `EvpnStore`；Docker/uvicorn 均固定 1 worker | `app/main.py`、`Dockerfile`、`docker-compose.yml` |
| 2 | 导入远端交换机看到的 all-active EVPN 通告 | `POST /api/v1/advertisements/import`（merge/replace），启动自动载入 `data/evpn_seed.json`（观测点 `remote-switch-dcgw01`，3 VTEP / 4 条段级 T1 / 5 条 VNI 级 T1 / 8 条 T2） | `app/models.py`、`data/evpn_seed.json` |
| 3 | Type-2 给出 `(VNI,MAC)` 唯一归属 ESI | 导入两阶段校验：同批或与现表 ESI 冲突即 `409 evpn_conflict`，整批不落库、版本不前进 | `test_conflicting_type2_import_is_409_and_atomic`；实测 409 响应 |
| 4 | 须同时有段级 + 对应 VNI 的 Type-1 才是下一跳 | `eligible[(esi,vni)]` 仅收录两级 T1 都 active 的 VTEP；与 Type-2 发布者身份无关，体现同段 all-active 别名 | `test_all_active_next_hops_include_peer_originator_rule`、`test_both_type1_levels_required` |
| 5 | 撤回指定 VTEP 在一个 ESI 的段级通告，保留 Type-2 | `POST /api/v1/withdrawals/segment` 仅翻转 `seg_t1` active；T2 明细不动，撤回后仍可查到 ESI/origin | `test_type2_routes_are_retained_after_withdrawal` |
| 6 | 逐 VNI 报“少了下一跳的 MAC 数 / 其中已无下一跳数” | 响应 `per_vni[].lost_next_hop_macs` 与 `.now_without_next_hop_macs`，含 totals | 实测：10100=3/0，10200=2/2，10300=0/0，合计 lost=5、无 NH=2 |
| 7 | 撤回不扫描 MAC 明细 | 维护 `mac_count[(vni,esi)]` 与索引，撤回只做集合 discard 与计数读取；响应自带 `work.mac_records_scanned=0` | “禁止访问的 MAC 字典”测试通过；10 万 MAC 实测撤回约 **92 µs** |
| 8 | 重复撤回报零变化 | 重复调用 `changed=false, duplicate=true`、所有计数 0、`state_version` 不变；审计仅 1 条 | `test_repeat_withdrawal_is_zero_change_and_keeps_version`；实测 JSON |
| 9 | 按 VNI 和 MAC 批查，整批同一生效状态 | `POST /api/v1/next-hops/query` 支持 `queries[]` 与 `{vni,macs[]}`；整批在同一 `RLock` 临界区完成，返回同一 `state_version` | `test_batch_snapshot_cross_vni_invariant_under_concurrency`（400 轮撤回/恢复并发） |
| 10 | Docker Compose 启动 | `docker compose up --build`，含 healthcheck、只读种子挂载、单副本 | `docker-compose.yml` / `Dockerfile`；YAML 已解析校验，healthcheck 命令本机实测退出码 0 |
| 11 | 撤回前后可直接试跑的 API 请求 | `scripts/try_requests.sh`（一键 curl）、`requests/api-requests.http`（12 组）、README 中关键 curl | 脚本实跑退出码 0，完整转录存 `sample-run.log`（684 行） |
| 12 | 附加能力 | dry-run 预演、restore、reset、撤回审计、VNI 汇总、MAC 列表、单查、多种 MAC/ESI 书写格式、Swagger `/docs` | 见 README API 表 |

### 演算口径说明

下一跳集合只由 `(ESI, VNI)` 决定，对归属该组的所有 MAC 完全一致，因此：

- 某 VTEP 在撤回前合格时，该组 `mac_count` 个 MAC 全部“少一个下一跳”；
- 撤回后合格集合若为空，则这些 MAC **全部**变成无下一跳，否则为 0。

`10300` 被特意设计为“撤回前就没有任何 VNI 级 T1”的对照组：它当前确实断路，
但本次撤回造成的 `lost` 与 `now_without_next_hop` 都为 0，避免把历史存量
误报成本次停用的新增影响。

---

## 二、实测结果（均在本工作区真实执行）

### 1. 单元/接口测试

环境：Python 3.11.2；FastAPI 0.165.0、uvicorn 0.54.0、pydantic 2.14.4、
httpx 0.28.1、pytest（依赖用 `get-pip.py --user --break-system-packages`
安装到用户目录；沙箱缺少 ensurepip、无 sudo）。

```
$ python3 -m pytest
26 passed, 1 warning in 0.47s
```

26 个用例全部通过，清单见 `pytest-run.log`，覆盖：格式规范化、种子计数、
all-active 同段对端发布、两级 T1 缺一不可、撤回逐 VNI 数字、T2 保留、
ESI 隔离、重复撤回幂等、404、restore、**禁止扫描 MAC 明细**、
**2 万 MAC 下计数正确**、批次版本一致、**并发快照不变量**，以及 9 个
TestClient HTTP 用例（含 409 原子冲突、422 空批次、reset）。

### 2. 真实 HTTP 演练

用与容器相同的入口启动：

```
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
```

`./scripts/try_requests.sh` 实跑退出码 0，转录在 `sample-run.log`。
脚本内 11 个调用全部 `HTTP 200`；另手工验证冲突导入为预期 `HTTP 409`，
服务日志无 5xx / Traceback（收尾统计访问日志：18×200、1×409，多出的 200
是报告写完后的 reset 与状态复核）。

关键实测响应（撤回 leaf1/ES1）：

```json
"state_version": 2,
"totals": { "vnis_in_scope": 3, "vnis_with_lost_macs": 2,
            "lost_next_hop_macs": 5, "now_without_next_hop_macs": 2 }
```

撤回后同批查询：10100 三个 MAC 的 `next_hop_count` 从 `[2,2,2]` 变 `[1,1,1]`
（仅剩 leaf2）；10200 两个 MAC 从 1 变 0 且 `"status":"no_next_hop"`；
由 leaf2 发布的 `02:...:01:02` 撤回前同样拥有 leaf1+leaf2 两个 NH。

重复撤回：

```json
{ "changed": false, "duplicate": true, "state_version": 2,
  "totals": { "lost_next_hop_macs": 0, "now_without_next_hop_macs": 0 } }
```

### 3. “不扫描 MAC 明细”的性能实测

灌入到 100,008 条 MAC（独立进程内基准，非 HTTP）：

```
import + 全量重建索引 : 1204.3 ms（仅导入允许全量）
首次撤回段级通告       : 91.7 µs，10100 lost = 100003
重复撤回               : changed=False, lost=0，22.0 µs
2 个 (VNI,MAC) 的批查  : 平均 5.1 µs
```

### 4. Docker 交付物核对

- `docker-compose.yml` 经 PyYAML 解析成功，服务名/端口/healthcheck 结构正确；
- Compose 中 healthcheck 的 Python one-liner 已对运行中的服务原样执行，退出码 0；
- `requirements.txt` 中三个精确版本均为本机实际从 PyPI 安装并通过测试的版本，
  `pip install --dry-run -r requirements.txt` 依赖解析通过。

### 5. 收尾改动核对

```
$ git status --short   # 初始提交为空树，以下均为新增未跟踪文件
.dockerignore  .gitignore  Dockerfile  README.md  REPORT.md(本文件)
app/{__init__,main,models,norm,store}.py
data/evpn_seed.json
docker-compose.yml  pytest.ini  requirements.txt
requests/api-requests.http
scripts/try_requests.sh
tests/{__init__,conftest,test_api,test_store}.py
sample-run.log  pytest-run.log
```

应用+测试+脚本约 1700 行；`.pytest_cache/`、`__pycache__/` 已加 `.gitignore`。
演练用的 uvicorn 进程在实测完成后被后台任务时长限制自动停止（已确认
`127.0.0.1:8000` 不再监听）；需要再试跑时重新执行
`python3 -m uvicorn app.main:app --port 8000` 或 `docker compose up --build`，
启动即自动载入撤回前的种子数据。

---

## 三、未完成 / 本环境未能验证的工作（如实记录）

1. **`docker compose up --build` 未在本沙箱实际执行**：环境中没有
   `docker`/`podman` 可执行文件，也无 sudo/apt 权限安装守护进程。
   已做的替代验证：Compose YAML 解析通过、healthcheck 命令实测通过、
   用 Dockerfile 的同一启动命令（`uvicorn app.main:app --workers 1`）
   完整跑通全部请求与测试。**镜像构建过程与 Compose 拉起仍建议在有
   Docker 的机器上执行一次最终确认**（按 README 第 2 节即可）。
2. 未解析真实 BGP EVPN 报文（MP-BGP/Route Distinguisher/Route Target 等），
   输入是等价语义的规范化 JSON；定位是“演练服务”而非协议栈。
3. 状态仅存进程内存，重启回到种子文件；撤回审计不跨进程保留。未接数据库。
4. 无鉴权、TLS、限流；按本机/演练网络使用设计。
5. 为保证快照语义必须单进程单 worker；若将来多副本，需要共享存储 +
   版本化快照，当前内存锁方案不再成立（README“已知边界”已写明）。
6. 未执行 `git commit`（任务只要求核对改动，未要求提交）；所有成果目前是
   工作区未跟踪文件，需要时可再提交。
