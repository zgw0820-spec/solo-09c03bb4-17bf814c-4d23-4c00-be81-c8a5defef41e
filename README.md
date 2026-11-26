# EVPN MAC 断路演练服务

接入链路停用前，网管需要知道：撤回某台 VTEP 在某个以太网段（ESI）上的
段级 Type-1 通告后，**哪些 VNI 里有多少 MAC 会少掉下一跳，其中多少会彻底
没有下一跳**。

本项目是一个**单进程 FastAPI 演练服务**：导入“一台远端交换机看到的”
all-active EVPN Type-1 / Type-2 通告，在内存里演算上述影响，并支持按
`(VNI, MAC)` 整批、快照一致地查询下一跳。

---

## 1. 演算规则（与需求逐条对应）

1. **Type-2 定 ESI**：每条 Type-2 给出 `(VNI, MAC) -> ESI` 的唯一归属。
   同一 `(VNI, MAC)` 导入不同 ESI 会返回 `409`，整批导入不落任何数据。
2. **两级 Type-1 才算下一跳**：在 MAC 归属的 ESI 下，一个 VTEP 必须同时有
   - 该 ESI 的**段级** Type-1（per-ES，Ethernet Tag 通常为 `0xFFFFFFFF`）；
   - 该 ESI 在**对应 VNI** 的 VNI 级 Type-1（per-EVI）。

   满足这两条的 VTEP 全部是下一跳（all-active 别名等价），**即使该 MAC 的
   Type-2 是同段另一台 VTEP 发布的**；Type-2 发布者身份本身不带来豁免。
3. **撤回段级通告**：`POST /api/v1/withdrawals/segment` 只把该
   `(ESI, VTEP)` 的段级 Type-1 置为失效，**Type-2 原样保留**。响应逐 VNI 给出
   - `lost_next_hop_macs`：少了一个下一跳的 MAC 数；
   - `now_without_next_hop_macs`：这些 MAC 中现在下一跳集合为空的数量。
4. **不扫描 MAC 明细**：下一跳集合只由 `(ESI, VNI)` 决定，对同组所有 MAC
   完全相同。服务维护 `(VNI, ESI) -> MAC 数` 计数器与合格 VTEP 索引，
   撤回是 O(相关 VNI 数) 的集合/字典操作，响应中 `work.mac_records_scanned=0`。
   测试用“禁止访问的 MAC 字典”和 10 万 MAC 性能实测固化了这一点。
5. **重复撤回报零变化**：第二次撤回同一 `(ESI, VTEP)` 返回
   `changed=false, duplicate=true`、全部计数为 0、`state_version` 不变，
   审计中也只有一次真实撤回。
6. **整批同一生效状态**：所有状态读写共用一把 `RLock`，批次查询在一个临界区
   内完成并返回同一个 `state_version`，撤回不可能插入批次中间。并发测试验证
   跨 VNI 的快照不变量。

---

## 2. 用 Docker Compose 启动（推荐）

```bash
docker compose up --build
# 启动后：
#   API 根地址  http://localhost:8000
#   Swagger     http://localhost:8000/docs
#   健康检查    http://localhost:8000/healthz
```

Compose 固定 1 个副本，容器内 uvicorn 固定 `--workers 1`：状态在单进程内存中，
多 worker 会各持一份表。内置种子文件 `data/evpn_seed.json` 以只读卷挂载，
修改后 `docker compose restart` 即可生效。

停止：`docker compose down`。

### 不用 Docker 的本地运行方式

需要 Python 3.11+：

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 1
```

---

## 3. 撤回前后，直接试跑

服务启动并健康后，另开一个终端，在仓库根目录执行一键脚本：

```bash
./scripts/try_requests.sh
# 或指定地址：
BASE_URL=http://localhost:8000 ./scripts/try_requests.sh
```

脚本会先调 reset 回到“撤回前”状态，然后依次演示：复位 → 概览 →
**撤回前整批查询** → 单查 → dry-run → **撤回** → **撤回后同批查询** →
**重复撤回（零变化）** → VNI 汇总 → 审计。

也可以在 VS Code / JetBrains 里打开 [`requests/api-requests.http`](requests/api-requests.http)
逐个发送。

### 三条最关键的 curl

```bash
ESI=00:11:11:11:11:11:11:11:11:01

# 撤回前整批查（state_version=1；10100 的 MAC 有 leaf1+leaf2，10200 只有 leaf1）
curl -s http://localhost:8000/api/v1/next-hops/query \
  -H 'Content-Type: application/json' \
  -d '{"queries":[
        {"vni":10100,"mac":"02:00:00:00:01:01"},
        {"vni":10100,"mac":"02:00:00:00:01:02"},
        {"vni":10200,"mac":"02:00:00:00:02:01"}]}'

# 撤回 leaf1 在 ES1 的段级 Type-1：预期总计 lost=5, now_without_next_hop=2
curl -s http://localhost:8000/api/v1/withdrawals/segment \
  -H 'Content-Type: application/json' \
  -d "{\"esi\":\"$ESI\",\"vtep\":\"leaf1\"}"

# 再发一次上面的批次查询：state_version=2；
# 10100 -> 只剩 leaf2；10200 -> next_hop_vteps=[] 且 status=no_next_hop
```

想恢复起点：

```bash
curl -s -X POST 'http://localhost:8000/api/v1/admin/reset?seed=default'
# 或只恢复段级通告：
curl -s -X POST http://localhost:8000/api/v1/withdrawals/segment/restore \
  -H 'Content-Type: application/json' -d "{\"esi\":\"$ESI\",\"vtep\":\"leaf1\"}"
```

---

## 4. 内置演练拓扑与预期数字

观测点 `remote-switch-dcgw01`，3 台 VTEP：

| 逻辑名 | 地址 | 说明 |
|---|---|---|
| `leaf1` | `198.51.100.11` | ES1 双归成员 |
| `leaf2` | `198.51.100.12` | ES1 / ES2 双归成员 |
| `leaf3` | `198.51.100.13` | ES2 双归成员 |

- **ES1** `00:11:...:01`：leaf1+leaf2。两台都有段级 T1 和 VNI 10100 的
  VNI 级 T1；VNI 10200 只有 leaf1 有 VNI 级 T1（leaf2 缺）；VNI 10300
  没有任何 VNI 级 T1（撤回前即已断，作为对照）。
- **ES2** `00:22:...:02`：leaf2+leaf3，VNI 10100 两级 T1 齐全。

Type-2 MAC 共 8 条（10100 中 ES1 有 3 个、ES2 有 2 个；10200 有 2 个；
10300 有 1 个），其中 `02:00:00:00:01:02` 的 Type-2 由 leaf2 发布。

**撤回 leaf1 / ES1 的段级通告后：**

| VNI | ES1 MAC 数 | 少掉下一跳 | 其中已无下一跳 | 撤回后 NH |
|---|---:|---:|---:|---|
| 10100 | 3 | 3 | 0 | `[leaf2]` |
| 10200 | 2 | 2 | **2** | `[]` |
| 10300 | 1 | 0 | 0（撤回前已空） | `[]` |
| **合计** |  | **5** | **2** |  |

ES2 的 MAC 与本次撤回完全无关，仍是 `[leaf2, leaf3]`。

---

## 5. HTTP API 一览

| 方法 & 路径 | 作用 |
|---|---|
| `GET  /healthz` | 健康检查（Compose healthcheck 用） |
| `GET  /` | 服务与端点发现页（JSON） |
| `GET  /api/v1/meta` | 当前版本号、数据来源、各表计数 |
| `POST /api/v1/advertisements/import` | 导入/合并或整表替换 EVPN 通告；ESI 冲突返回 409 |
| `POST /api/v1/admin/reset?seed=default\|empty` | 复位到种子数据 / 清空；也支持带 body 直接替换 |
| `POST /api/v1/withdrawals/segment` | 撤回段级 T1，逐 VNI 报影响；支持 `"dry_run": true` |
| `POST /api/v1/withdrawals/segment/restore` | 恢复段级 T1，方便反复演练 |
| `GET  /api/v1/withdrawals` | 撤回审计记录 |
| `POST /api/v1/next-hops/query` | **批量** `{queries:[{vni,mac}]}` 或 `{vni, macs:[]}`，同快照 |
| `GET  /api/v1/next-hops?vni=&mac=` | 单个查询 |
| `GET  /api/v1/macs?vni=` | 列出 MAC 明细及当前 NH（展示用，允许扫描） |
| `GET  /api/v1/vnis/summary` | 按 VNI/ESI 汇总 MAC 数与当前断路数 |

MAC 支持 `aa:bb:...`、`aa-bb-...`、无分隔 12 位 hex、Cisco `aabb.ccdd.eeff`；
ESI 支持冒号/横杠分隔 10 字节或 20 位 hex；`vtep` 字段可填逻辑 `id` 或 IP。

### 导入报文格式

```json
{
  "source": "remote-switch-dcgw01",
  "mode": "merge",
  "vteps": [{ "id": "leaf1", "address": "198.51.100.11" }],
  "type1_ethernet_ad": [
    { "esi": "00:11:...:01", "vtep": "leaf1", "level": "segment" },
    { "esi": "00:11:...:01", "vtep": "leaf1", "level": "vni", "vni": 10100 }
  ],
  "type2_mac": [
    { "vni": 10100, "mac": "02:00:00:00:01:01",
      "esi": "00:11:...:01", "vtep": "leaf1" }
  ]
}
```

`level` 缺省时按是否提供 `vni` 推断；也接受 `per-es` / `per-evi` 别名。

---

## 6. 代码结构与测试

```
app/
  main.py      # FastAPI 路由 / 生命周期种子加载 / 异常处理
  models.py    # Pydantic 请求模型与字段规范化、批查两种写法合并
  store.py     # 线程安全内存表、聚合索引、撤回演算、快照批查
  norm.py      # MAC / ESI / VNI / IP 规范化
data/evpn_seed.json        # 内置演练数据（撤回前状态）
requests/api-requests.http # 可逐个发送的请求
scripts/try_requests.sh    # 一键 curl 全流程
tests/                     # 26 个 pytest 用例（含禁扫描测试与并发快照测试）
Dockerfile / docker-compose.yml
```

跑测试：

```bash
python3 -m pytest
```

最近一次结果：`26 passed`（详见 [REPORT.md](REPORT.md) 的实测记录）。

## 7. 已知边界

- 纯内存态：进程/容器重启后回到种子文件；需要留痕可看
  `GET /api/v1/withdrawals`，但没有外部数据库。
- 只建模演练所需字段（ESI/VNI/MAC/VTEP/两级 T1），不解析完整 BGP 报文、
  不处理 MAC mobility、Type-3/Type-4 等其它路由类型。
- 无鉴权，仅设计为本机/演练网络内使用。
- 必须保持单进程单 worker；横向扩容需要把状态下沉到共享存储并重新设计
  快照/版本机制。
