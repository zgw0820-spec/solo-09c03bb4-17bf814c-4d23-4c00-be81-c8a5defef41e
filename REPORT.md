# 收尾核对报告（代理 ARP 代答判定 / IPv4 绑定 / 实测 / 待补）

日期：2026-11-26 ｜ 分支：`main` ｜ 基线提交：`782182f`（platform archive；
本轮在其工作树上增量修改，**未创建新的 git commit**）

---

## 一、需求对照与已实现功能

| # | 要求 | 实现方式 | 证据 |
|---|---|---|---|
| 1 | 值班员按 VNI 批查目标 IPv4，确认哪些 ARP 可代答 | 新增 `POST /api/v1/proxy-arp/query`，支持 `{queries:[{vni,address}]}` 跨 VNI 批查，也支持 `{vni, ips:[...]}` 简写（`addresses`/`targets`/`ip`/`target` 均为别名） | `app/main.py`、`app/models.py: ProxyArpBatchIn/ProxyArpQueryIn` |
| 2 | 整批读取同一生效状态 | 整批在同一把 `RLock` 临界区内完成，返回同一 `state_version` 与 `snapshot_consistent=true` | `store.py: batch_proxy_arp`；`test_batch_proxy_arp_carries_single_version_and_mixes_vnis` |
| 3 | Type-2 可声明一个 IPv4 地址 | `Type2In` 新增可选 `ipv4`（别名 `ip`/`ip_address`/`ipv4_address`），仅接受合法 IPv4；明细存 `macs[(vni,mac)].ipv4`，派生 `ip_bindings[(vni,ipv4)] -> set[mac]` | `norm.py: normalize_ipv4`、`store.py: _rebuild_derived` |
| 4 | merge 按原导入顺序更新；省略 ipv4 沿用旧绑定，填 null 清除 | 用 `model_fields_set` 区分“字段省略”与“显式 null”：省略→取旧值；显式地址→更新；显式 null→置 None；同批同 MAC 多条按列表顺序逐条生效；replace 只认新表（省略即无绑定） | `store.py: import_batch` 阶段 1/2；`test_merge_omitted_ipv4_keeps_existing_binding`、`test_merge_explicit_null_clears_binding`、`test_merge_applies_in_import_order`、`test_replace_uses_only_new_table_bindings` |
| 5 | 整表替换只采用新表绑定，拒收后沿用原判定 | replace 在两阶段提交的阶段 2 才 `_init_empty()`；任何 ESI 冲突（409）/校验失败（422）都在阶段 1 抛出，旧表、旧绑定、旧版本号原样保留 | `test_rejected_replace_keeps_old_bindings_and_decisions`、HTTP 层同名用例 |
| 6 | 同 VNI 同地址多 MAC 声明，即使只有一个可达也判冲突 | 代理判定先看 `ip_bindings` 集合大小：`>1` 直接 `flood / duplicate_mac_claims`，不看下一跳可达性；测试先造冲突再撤回 leaf1，验证仅剩单声明可达时仍泛洪 | `test_duplicate_mac_claim_is_conflict_even_if_only_one_reachable` |
| 7 | 仅唯一声明且该 MAC 有有效下一跳才返回 MAC 代答，其余泛洪并给原因 | 四种结果：`ok`（代答，返回 MAC/ESI/下一跳 VTEP）、`no_binding`、`duplicate_mac_claims`、`no_valid_next_hop`；每个泛洪结果都带稳定 `reason_code` 与中文 `reason` | `store.py: _proxy_arp_one`；`test_proxy_reply_for_unique_claim_with_next_hop` 等 |
| 8 | 批查只读目标地址绑定；段级撤回不扫描 IP 绑定或 MAC 明细 | 代理批查只对 `ip_bindings` 做精确 `get()`（禁遍历字典测试固化）；撤回路径完全不引用 `ip_bindings`/`macs`（全禁字典测试固化），绑定表撤回前后内容一致 | `test_proxy_arp_batch_does_not_scan_binding_table`、`test_withdrawal_never_reads_ipv4_bindings`、`test_withdrawal_does_not_touch_ipv4_bindings` |
| 9 | Docker Compose 启动 | 沿用原 `docker-compose.yml`/`Dockerfile`（本轮未改启动方式）；YAML 解析、healthcheck 命令、requirements 解析均本机复验 | 见第三节 |
| 10 | 附可试的“地址冲突解除”和“最后一个下一跳撤回” API 请求 | `scripts/try_requests.sh` 步骤 5/5b/6/6b 与 10；`requests/api-requests.http` 第 5–10 组；README 关键 curl | 实跑转录 `sample-run.log`（20 个调用全 200） |
| 11 | 完工前核对改动并自测 | 53 个 pytest 全绿、真实 uvicorn 端到端跑通、性能实测、文档/日志同步更新 | 本报告第二、三节 |

### 关键设计取舍：为什么“同址多 MAC”不在导入时报 409

`(VNI, MAC)` 的 ESI 唯一性是硬不变量（延续原设计，冲突 409、整批原子拒收）。
而同一 IPv4 被多个 MAC 声明在 EVPN 里是**需要被观测并处置的运行态**（重复
IP/地址漂移），任务也明确要求“试地址冲突解除”。因此导入允许这种状态落表，
由代理 ARP 查询统一判 `duplicate_mac_claims` 泛洪；值班员随后通过 merge 导入
新绑定（改址或 `null` 清除）即可解除，解除后立即恢复代答。该取舍已写入
README“已知边界”。

### 判定口径（`_proxy_arp_one`）

1. `ip_bindings` 中无该 `(vni, address)` → `flood / no_binding`；
2. 声明 MAC 集合 ≥ 2 → `flood / duplicate_mac_claims`（不看可达性）；
3. 唯一 MAC，但其 `(esi, vni)` 合格下一跳集合为空 → `flood / no_valid_next_hop`；
4. 唯一 MAC 且存在合格下一跳 → `proxy_reply`，返回 MAC、ESI 与下一跳 VTEP 列表。

---

## 二、实测结果（均在本工作区真实执行）

### 1. 单元/接口测试

环境：Python 3.11.2；FastAPI 0.165.0、pydantic 2.14.4、httpx 0.28.1、
pytest 9.2.0（沙箱无 pip/venv，用 `get-pip.py --user --break-system-packages`
引导，依赖装在用户目录）。

```
$ python3 -m pytest
53 passed, 1 warning in 0.66s
```

逐用例清单见 `pytest-run.log`。分布：

| 文件 | 用例数 | 本轮新增重点 |
|---|---:|---|
| `tests/test_store.py` | 18 | 新增 `normalize_ipv4` 严格校验（含 IPv6/前导零拒收） |
| `tests/test_api.py` | 9 | 原有 HTTP 流程，全部无回归 |
| `tests/test_proxy_arp.py` | 18 | 代答/三种泛洪、冲突即达仅一个也泛洪、冲突解除（改址/null）、merge 三态与导入顺序、replace 只认新表、拒收原子性、批查禁扫绑定表、撤回禁触绑定表、最后下一跳撤回翻转 |
| `tests/test_proxy_arp_api.py` | 8 | 两种请求写法与别名、冲突解除全 HTTP 链路、最后下一跳撤回、省略/null、422（坏地址/IPv6/空批）、replace 409 后旧判定保留 |
| 合计 | **53** | 原 26 个全部保留通过，净增 27 个 |

### 2. 真实 HTTP 端到端（与容器同一启动命令）

```
python3 -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --workers 1
./scripts/try_requests.sh        # 退出码 0，20 个调用全部 HTTP 200
```

完整转录在 `sample-run.log`（1322 行）。关键实测响应：

- 撤回前代理批查（5 目标）：`proxy_reply_count=3, flood_count=2`，
  `10.1.1.10/11` 代答（NH=leaf1+leaf2），`10.99.99.99 -> no_binding`，
  `10.3.3.10 -> no_valid_next_hop`；
- 制造同址冲突后查 `10.1.1.10`：`action=flood, reason_code=duplicate_mac_claims,
  claim_count=2, claim_macs=[02:..:01:01, 02:..:01:03]`；
- 把抢占声明改到 `10.1.1.30` 后：两个地址均恢复 `proxy_reply / ok`；
- 省略 `ipv4` 重新通告 → 绑定沿用；显式 `ipv4:null` → 再查该地址 `no_binding`；
- 撤回 leaf1/ES1 段级通告后批查 4 目标：`10.2.2.10`、`10.2.2.99` 由代答翻转为
  `flood / no_valid_next_hop`（10200 仅 leaf1 一个 NH，即“最后一个下一跳撤回”），
  `10.1.1.10` 仍由 leaf2 代答，`10.3.3.10` 维持无下一跳；
- 重复撤回：`changed=false, duplicate=true`，计数全 0，版本不变。

错误路径手工验证：坏 IPv4 / IPv6 / 空批次 → `422`；ESI 冲突导入 → `409`；
服务日志无任何 Traceback/5xx。

### 3. 不扫表与性能实测（隔离模式 `-sP`，依赖在独立目录）

灌到 20,007 条 IPv4 绑定后：

```
import 20000 ipv4 bindings : 548.0 ms（仅导入提交允许全量重建索引）
3 目标代理 ARP 批查         : 9.5 µs/批（与绑定总量无关，纯字典精确查找）
段级撤回                    : 78.9 µs，lost=20005，mac_records_scanned=0
撤回后 ip_bindings          : 原样保留（如 10200/10.2.2.10 绑定仍在）
```

另以“禁止遍历/禁止 get 的字典”在测试中固化：代理批查不遍历绑定表、
撤回流程完全不读取绑定表与 MAC 明细。

### 4. Docker 交付物核对

- `docker compose config` 等价校验：PyYAML 解析通过，服务名、端口、
  healthcheck 结构正确；
- Compose/Dockerfile 中的 healthcheck Python one-liner 对运行中的服务原样
  执行，退出码 0；
- `pip install --dry-run -r requirements.txt` 依赖解析通过，三个精确版本即本机
  实测版本。

### 5. 改动清单

```
app/norm.py      # +normalize_ipv4（仅 IPv4，拒收 IPv6/前导零）
app/models.py    # Type2In +ipv4 三态字段；新增 ProxyArpQueryIn / ProxyArpBatchIn
app/store.py     # macs 明细 +ipv4；新增 ip_bindings 派生索引与重建；
                 #   import 两阶段支持 merge 三态/replace 只认新表；
                 #   新增 _proxy_arp_one / batch_proxy_arp；_next_hop_one 输出 ipv4；
                 #   meta 计数 +ipv4_bindings
app/main.py      # 新增 POST /api/v1/proxy-arp/query；根端点清单与应用描述更新
data/evpn_seed.json   # 8 条 Type-2 中 7 条补 IPv4（保留 1 条无绑定作三态演练）
tests/conftest.py     # 新增种子 IPv4 常量
tests/test_proxy_arp.py      # 新增 18 个存储层用例
tests/test_proxy_arp_api.py  # 新增 8 个 HTTP 用例
tests/test_store.py          # +normalize_ipv4 用例
scripts/try_requests.sh      # 重写为 20 步，含冲突解除与最后下一跳撤回
requests/api-requests.http   # 扩到 16 组请求
README.md / REPORT.md / sample-run.log / pytest-run.log  # 同步更新
```

---

## 三、未完成 / 本环境未能验证的工作（如实记录）

1. **`docker compose up --build` 未在本沙箱实际执行**：环境无 `docker`/`podman`
   也无权限安装。替代验证同基线：Compose YAML 解析通过、healthcheck 命令实测
   退出码 0、用 Dockerfile 同一启动命令（`uvicorn app.main:app --workers 1`）
   跑通全部请求与测试。**镜像构建与 Compose 拉起仍建议在有 Docker 的机器上
   终验一次**（README 第 2 节）。
2. Type-2 的 IPv6 地址按需求范围显式拒收（422），未实现 ND/IPv6 代答。
3. 未解析真实 BGP EVPN 报文（RD/RT/MP-BGP 等），输入仍是等价语义 JSON；
   未建模 MAC mobility、Type-3/Type-4。
4. 状态仅存进程内存，重启回到种子文件；撤回审计不跨进程保留，未接数据库。
5. 无鉴权、TLS、限流；定位为本机/演练网络使用。
6. 单进程单 worker 是快照语义的前提；多副本需共享存储 + 版本化快照重新设计。
7. 未执行 `git commit`（任务要求核对改动、未要求提交）；工作区当前仍是基线
   提交上的未跟踪/修改状态，需要时可再提交。
