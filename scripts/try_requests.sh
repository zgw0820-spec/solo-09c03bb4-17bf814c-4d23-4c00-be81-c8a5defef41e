#!/usr/bin/env bash
# EVPN MAC 断路演练：撤回前后一整套可直接试跑的 API 请求。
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
call "1. 状态概览 / 计数" GET "/api/v1/meta"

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

# 4) 可选：dry-run 预演，不改变状态
DRY="{\"esi\":\"$ESI\",\"vtep\":\"leaf1\",\"dry_run\":true}"
call "4. 撤回预演 dry_run（只算影响，不改状态）" \
  POST "/api/v1/withdrawals/segment" "$DRY"

# 5) 真正撤回 leaf1 在 ES1 的段级 Type-1，保留 Type-2
WITHDRAW="{\"esi\":\"$ESI\",\"vtep\":\"leaf1\"}"
call "5. 【撤回】leaf1 在 ES1 的段级 Type-1，逐 VNI 报影响" \
  POST "/api/v1/withdrawals/segment" "$WITHDRAW"

# 6) 撤回后：同一批请求再跑一遍
call "6. 【撤回后】同一批查询：10100 剩 leaf2；10200 已无下一跳" \
  POST "/api/v1/next-hops/query" "$BEFORE_BATCH"

# 7) 重复撤回：零变化
call "7. 【重复撤回】必须 changed=false 且计数全 0、版本不变" \
  POST "/api/v1/withdrawals/segment" "$WITHDRAW"

# 8) VNI 汇总：当前各 VNI 已断路 MAC 数
call "8. VNI 汇总（当前无下一跳 MAC 数）" GET "/api/v1/vnis/summary"

# 9) 审计记录
call "9. 撤回审计（只有一次真实撤回）" GET "/api/v1/withdrawals"

echo
echo "======================================================================"
echo "完成。当前服务停留在 leaf1/ES1 段级通告已撤回的状态。"
echo "可继续手工试跑，或执行："
echo "  curl -X POST '$BASE_URL/api/v1/withdrawals/segment/restore' \\"
echo "       -H 'Content-Type: application/json' -d '$WITHDRAW'"
echo "或重新执行本脚本 / POST /api/v1/admin/reset?seed=default 回到起点。"
