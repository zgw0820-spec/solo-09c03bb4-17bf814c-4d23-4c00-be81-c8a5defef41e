#!/usr/bin/env bash
# EVPN MAC 断路 / 代理 ARP 演练：撤回前后一整套可直接试跑的 API 请求。
#
# 用法：
#   ./scripts/try_requests.sh
#   BASE_URL=http://localhost:8000 ./scripts/try_requests.sh
#
# 脚本会先 reset 回内置种子表，因此可反复运行。
set -u

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
ESI="00:11:11:11:11:11:11:11:11:01"

if command -v jq >/dev/null 2>&1; then
  PRETTY=(jq .)
else
  PRETTY=(python3 -m json.tool --no-ensure-ascii)
fi

call() {
  local title="$1" method="$2" path="$3" data="${4:-}"
  echo
  echo "======================================================================"
  echo "## $title"
  if [[ -n "$data" ]]; then
    echo "curl -X $method \"$BASE_URL$path\" -H 'Content-Type: application/json' -d '$data'"
  else
    echo "curl -X $method \"$BASE_URL$path\""
  fi
  echo "----------------------------------------------------------------------"
  local tmp code
  tmp="$(mktemp)"
  if [[ -n "$data" ]]; then
    code="$(curl -sS -o "$tmp" -w '%{http_code}' -X "$method" "$BASE_URL$path" \
      -H 'Content-Type: application/json' -d "$data")" || true
  else
    code="$(curl -sS -o "$tmp" -w '%{http_code}' -X "$method" "$BASE_URL$path")" || true
  fi
  echo "HTTP $code"
  "${PRETTY[@]}" < "$tmp" 2>/dev/null || cat "$tmp"
  rm -f "$tmp"
}

echo "等待服务就绪 $BASE_URL/healthz ..."
curl -sS --retry 15 --retry-connrefused --retry-delay 1 \
  "$BASE_URL/healthz" | "${PRETTY[@]}"

# 0) 复位到“撤回前”的种子状态，保证脚本可重复
call "0. 复位到内置演练数据（撤回前状态）" POST "/api/v1/admin/reset?seed=default"

# 1) 概览
call "1. 状态概览 / 计数（含 ipv4_bindings）" GET "/api/v1/meta"

# 2) 撤回前：整批查下一跳（含同段另一台设备发布的 MAC）
BEFORE_BATCH='{
  "queries": [
    {"vni": 10100, "mac": "02:00:00:00:01:01"},
    {"vni": 10100, "mac": "02:00:00:00:01:02"},
    {"vni": 10100, "mac": "02:00:00:00:01:03"},
    {"vni": 10200, "mac": "02:00:00:00:02:01"},
    {"vni": 10200, "mac": "02:00:00:00:02:02"}
  ]
}'
call "2. 【撤回前】按 VNI+MAC 整批查下一跳（同一 state_version）" \
  POST "/api/v1/next-hops/query" "$BEFORE_BATCH"

# 3) 单查（也演示 Cisco 点分 MAC 写法）
call "3. 单个查询（点分 MAC 0200.0000.0102 也能识别）" \
  GET "/api/v1/next-hops?vni=10100&mac=0200.0000.0102"

# 4) 代理 ARP：撤回前按目标 IPv4 整批判定
PROXY_BATCH='{
  "queries": [
    {"vni": 10100, "address": "10.1.1.10"},
    {"vni": 10100, "address": "10.1.1.11"},
    {"vni": 10100, "address": "10.99.99.99"},
    {"vni": 10300, "address": "10.3.3.10"},
    {"vni": 10200, "address": "10.2.2.10"}
  ]
}'
call "4. 【代理 ARP·撤回前】批查目标 IPv4：可代答 / 无绑定泛洪 / 无下一跳泛洪" \
  POST "/api/v1/proxy-arp/query" "$PROXY_BATCH"

# 4b) 代理 ARP 简写形式：同一 VNI + 地址列表（ips 别名）
call "4b. 代理 ARP 简写 {vni, ips:[...]}（整批同快照）" \
  POST "/api/v1/proxy-arp/query" \
  '{"vni": 10100, "ips": ["10.1.1.10", "10.1.1.20", "10.1.1.21"]}'

# 5) 制造地址冲突：让 02:..:01:03 也声明 10.1.1.10（与 02:..:01:01 撞地址）
CONFLICT='{
  "mode": "merge",
  "type2_mac": [
    {"vni": 10100, "mac": "02:00:00:00:01:03",
     "esi": "00:11:11:11:11:11:11:11:11:01", "vtep": "leaf1", "ipv4": "10.1.1.10"}
  ]
}'
call "5. 【制造冲突】merge 一条同址异 MAC 的 Type-2（合法状态，代答时判冲突）" \
  POST "/api/v1/advertisements/import" "$CONFLICT"

call "5b. 冲突地址的代理 ARP：两个 MAC 声明 -> 必须泛洪（duplicate_mac_claims）" \
  POST "/api/v1/proxy-arp/query" \
  '{"queries": [{"vni": 10100, "address": "10.1.1.10"}]}'

# 6) 解除冲突：把抢占声明改到 10.1.1.30，原地址恢复唯一声明、可代答
RESOLVE='{
  "mode": "merge",
  "type2_mac": [
    {"vni": 10100, "mac": "02:00:00:00:01:03",
     "esi": "00:11:11:11:11:11:11:11:11:01", "vtep": "leaf1", "ipv4": "10.1.1.30"}
  ]
}'
call "6. 【冲突解除】把第二个声明改到 10.1.1.30（按导入顺序更新绑定）" \
  POST "/api/v1/advertisements/import" "$RESOLVE"

call "6b. 解除后再查：10.1.1.10 与 10.1.1.30 都恢复可代答" \
  POST "/api/v1/proxy-arp/query" \
  '{"queries": [
      {"vni": 10100, "address": "10.1.1.10"},
      {"vni": 10100, "address": "10.1.1.30"}]}'

# 6c) 演示省略 / null 语义：省略 ipv4 沿用旧绑定，显式 null 清除
call "6c. merge 省略 ipv4（沿用 10.1.1.30）；再显式 null 清除绑定" \
  POST "/api/v1/advertisements/import" \
  '{"mode": "merge", "type2_mac": [
      {"vni": 10100, "mac": "02:00:00:00:01:03",
       "esi": "00:11:11:11:11:11:11:11:11:01", "vtep": "leaf1"}]}'

call "6d. 显式 ipv4:null 清除 02:..:01:03 的绑定（清除后该地址无绑定→泛洪）" \
  POST "/api/v1/advertisements/import" \
  '{"mode": "merge", "type2_mac": [
      {"vni": 10100, "mac": "02:00:00:00:01:03",
       "esi": "00:11:11:11:11:11:11:11:11:01", "vtep": "leaf1", "ipv4": null}]}'

call "6e. 复核：10.1.1.30 已无绑定（no_binding），10.1.1.10 仍可代答" \
  POST "/api/v1/proxy-arp/query" \
  '{"queries": [
      {"vni": 10100, "address": "10.1.1.30"},
      {"vni": 10100, "address": "10.1.1.10"}]}'

# 7) 可选：dry-run 预演，不改变状态
DRY="{\"esi\":\"$ESI\",\"vtep\":\"leaf1\",\"dry_run\":true}"
call "7. 撤回预演 dry_run（只算影响，不改状态）" \
  POST "/api/v1/withdrawals/segment" "$DRY"

# 8) 真正撤回 leaf1 在 ES1 的段级 Type-1，保留 Type-2 / IPv4 绑定
WITHDRAW="{\"esi\":\"$ESI\",\"vtep\":\"leaf1\"}"
call "8. 【撤回】leaf1 在 ES1 的段级 Type-1，逐 VNI 报影响（不扫 MAC/IP 明细）" \
  POST "/api/v1/withdrawals/segment" "$WITHDRAW"

# 9) 撤回后：下一跳批次重跑
call "9. 【撤回后】下一跳批次：10100 剩 leaf2；10200 已无下一跳" \
  POST "/api/v1/next-hops/query" "$BEFORE_BATCH"

# 10) 【最后一个下一跳撤回】10200 原本只有 leaf1 一个合格下一跳
call "10. 【代理 ARP·最后下一跳撤回】10.2.2.10 由可代答变为泛洪(no_valid_next_hop)；10.1.1.10 仍可代答(leaf2)" \
  POST "/api/v1/proxy-arp/query" \
  '{"queries": [
      {"vni": 10200, "address": "10.2.2.10"},
      {"vni": 10200, "address": "10.2.2.99"},
      {"vni": 10100, "address": "10.1.1.10"},
      {"vni": 10300, "address": "10.3.3.10"}]}'

# 11) 重复撤回：零变化
call "11. 【重复撤回】必须 changed=false 且计数全 0、版本不变" \
  POST "/api/v1/withdrawals/segment" "$WITHDRAW"

# 12) VNI 汇总：当前各 VNI 已断路 MAC 数
call "12. VNI 汇总（当前无下一跳 MAC 数）" GET "/api/v1/vnis/summary"

# 13) 审计记录
call "13. 撤回审计（只有一次真实撤回）" GET "/api/v1/withdrawals"

echo
echo "======================================================================"
echo "完成。当前服务停留在 leaf1/ES1 段级通告已撤回的状态。"
echo "可继续手工试跑，或执行："
echo "  curl -X POST '$BASE_URL/api/v1/withdrawals/segment/restore' \\"
echo "       -H 'Content-Type: application/json' -d '$WITHDRAW'"
echo "或重新执行本脚本 / POST /api/v1/admin/reset?seed=default 回到起点。"
