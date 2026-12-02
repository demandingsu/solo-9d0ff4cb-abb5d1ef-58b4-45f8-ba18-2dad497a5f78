#!/usr/bin/env bash
# 实测轮次端到端手动试跑：中段重走 + 旧轮补报 + 沿用传播/幂等/退回。
#
# 用法：
#   scripts/rounds_demo.sh [BASE_URL]
# 默认 BASE_URL=http://127.0.0.1:8000（即 docker compose up 后的服务，
# 也可指向本地 uvicorn）。只依赖 curl 与 python3 标准库。
#
# 场景（6 个提示，4 次换装；排程本身零补时即可行）：
#   提示秒轴 0, 8, 18, 38, 60, 95（每提示补时上限 20）
#   换装 A 甲  离台1 -> 返场2  计划6s   （整段在中段起点之前）
#   换装 B 乙  离台2 -> 返场4  计划24s （返场==起点4：新轮重测；离台2<4 标出离台提示）
#   换装 C 丙  离台3 -> 返场5  计划20s （新轮重测；离台3<4 标出离台提示）
#   换装 D 丁  离台4 -> 返场6  计划30s （新轮重测；离台==起点）
set -euo pipefail

BASE="${1:-http://127.0.0.1:8000}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

c_info() { printf '\033[36m>> %s\033[0m\n' "$*"; }
c_ok()   { printf '\033[32m✓ %s\033[0m\n' "$*"; }
c_warn() { printf '\033[33m! %s\033[0m\n' "$*"; }

jprint() {
  python3 -c "import sys,json;print(json.dumps(json.load(sys.stdin),ensure_ascii=False,indent=2))"
}
jget() {
  python3 -c 'import sys,json; d=json.load(sys.stdin); print(d'"$1"')'
}

# req METHOD PATH [JSON_BODY] -> sets RESP_CODE / RESP_BODY
req() {
  local method="$1" path="$2" body="${3:-}"
  if [ -n "$body" ]; then
    RESP_CODE="$(curl -sS -o "$TMP_DIR/resp.json" -w '%{http_code}' \
      -X "$method" -H 'Content-Type: application/json' -d "$body" "$BASE$path")"
  else
    RESP_CODE="$(curl -sS -o "$TMP_DIR/resp.json" -w '%{http_code}' \
      -X "$method" "$BASE$path")"
  fi
  RESP_BODY="$(cat "$TMP_DIR/resp.json")"
}

show_resp() { echo "$RESP_BODY" | jprint; }

wait_ready() {
  for _ in $(seq 1 60); do
    if curl -sS -o /dev/null "$BASE/"; then return 0; fi
    sleep 0.5
  done
  echo "服务在 $BASE 不可达" >&2; exit 1
}

wait_job() {
  local id="$1"
  for _ in $(seq 1 100); do
    req GET "/api/schedules/$id"
    local st
    st="$(printf '%s' "$RESP_BODY" | jget '["status"]')"
    if [ "$st" != "pending" ] && [ "$st" != "running" ]; then return 0; fi
    sleep 0.1
  done
  echo "job $id timed out" >&2; exit 1
}

wait_ready
c_info "服务就绪：$BASE （Swagger /docs）"

# --------------------------------------------------------------------------- #
# 1. 准备提示与换装（每次运行都清理旧换装，提示整套重设）
# --------------------------------------------------------------------------- #
c_info "清理旧换装并写入 6 个提示"
# 用标准库逐个删除旧换装（DELETE 返回 204），保证重复运行时换装号可追踪。
curl -sS "$BASE/api/changes" | python3 -c '
import sys, json, urllib.request
base = "'"$BASE"'"
for c in json.load(sys.stdin):
    req = urllib.request.Request(base + "/api/changes/%d" % c["id"], method="DELETE")
    urllib.request.urlopen(req).read()
'
req PUT /api/cues '{"cues":[
  {"scheduled_second":0,"extra_cap":20},
  {"scheduled_second":8,"extra_cap":20},
  {"scheduled_second":18,"extra_cap":20},
  {"scheduled_second":38,"extra_cap":20},
  {"scheduled_second":60,"extra_cap":20},
  {"scheduled_second":95,"extra_cap":20}
]}'
[ "$RESP_CODE" = "200" ] || { echo "cues 写入失败: $RESP_BODY"; exit 1; }
c_ok "提示已写入（1..6）"

post_change() {
  local payload="$1"
  req POST /api/changes "$payload"
  [ "$RESP_CODE" = "201" ] || { echo "换装登记失败: $RESP_BODY"; exit 1; }
  echo "$RESP_BODY" | jget '["id"]'
}

A="$(post_change '{"actor":"甲","exit_cue":1,"return_cue":2,"duration_seconds":6}')"
B="$(post_change '{"actor":"乙","exit_cue":2,"return_cue":4,"duration_seconds":24}')"
C="$(post_change '{"actor":"丙","exit_cue":3,"return_cue":5,"duration_seconds":20}')"
D="$(post_change '{"actor":"丁","exit_cue":4,"return_cue":6,"duration_seconds":30}')"
c_ok "换装号：A(甲 1→2)=#$A  B(乙 2→4)=#$B  C(丙 3→5)=#$C  D(丁 4→6)=#$D"

# --------------------------------------------------------------------------- #
# 2. 排程（有解）——实测轮次只能挂在 feasible 排程上
# --------------------------------------------------------------------------- #
c_info "提交排程并等待有解"
req POST /api/schedules
SID="$(echo "$RESP_BODY" | jget '["id"]')"
wait_job "$SID"
req GET "/api/schedules/$SID"
echo "$RESP_BODY" | python3 -c '
import sys,json
j=json.load(sys.stdin)
print("排程 #%s 状态=%s 总补时=%s 秒；服务顺序=%s" % (j["id"], j["status"], j["total_extra"], j["permutation"]))
for a in j["assignments"]:
    print("  换装 #%s %s: %s..%s 秒" % (a["change_id"], a["actor"], a["start_second"], a["end_second"]))
'
[ "$(echo "$RESP_BODY" | jget '["status"]')" = "feasible" ] || { echo "排程非 feasible，无法继续"; exit 1; }
c_ok "排程 #$SID 有解，下面在它上面加实测轮次"

# --------------------------------------------------------------------------- #
# 3. 第 1 轮（首轮：四次换装全部负责实测）。故意只报 B/C/D，留 A 待测，
#    以演示“实测未报齐也能开新轮”和后续“旧轮补报”。
# --------------------------------------------------------------------------- #
c_info "创建第 1 轮（首轮全段首测，start_cue 默认 1）"
req POST "/api/schedules/$SID/rounds" '{}'
[ "$RESP_CODE" = "201" ] || { show_resp; exit 1; }
c_ok "第 1 轮已建立：4 个换装项全部 responsible=true、状态待测"

c_info "首轮填报 B/C/D 实测整秒（A 暂不补，保持待测）"
for pair in "$B:25" "$C:21" "$D:31"; do
  cid="${pair%%:*}"; sec="${pair##*:}"
  req PUT "/api/schedules/$SID/rounds/1/measurements/$cid" "{\"seconds\":$sec}"
  [ "$RESP_CODE" = "200" ] || { echo "填报失败: $RESP_BODY"; exit 1; }
  c_ok "首轮 换装 #$cid 实测 ${sec}s"
done

# --------------------------------------------------------------------------- #
# 4. 中段重走：从第 1 轮选起点提示 4 开第 2 轮
# --------------------------------------------------------------------------- #
c_info "从第 1 轮选提示 #4 作为中段起点，开第 2 轮（A 仍未报齐也允许）"
req POST "/api/schedules/$SID/rounds" '{"source_round_no":1,"start_cue":4}'
[ "$RESP_CODE" = "201" ] || { show_resp; exit 1; }
echo "$RESP_BODY" | python3 -c '
import sys,json
r=json.load(sys.stdin)
print("第 %s 轮：source=%s start_cue=%s；负责 %s 项，已报 %s，待测 %s" % (
  r["round_no"], r["source_round_no"], r["start_cue"], r["responsible_count"], r["reported_count"], r["pending_count"]))
for it in r["items"]:
    tag = "本轮重测" if it["responsible"] else "沿用第%s轮" % it["measurement_round_no"]
    mark = "  | " + it["exit_marker"] if it["exit_marker"] else ""
    print("  换装 #%s %s 提示%s→%s：%s；测量轮次=第%s轮 秒数=%s [%s]%s" % (
      it["change_no"], it["actor"], it["exit_cue"], it["return_cue"], tag,
      it["measurement_round_no"], it["seconds"] if it["seconds"] is not None else "null",
      it["status_text"], mark))
'
c_ok "分类符合规则：A(返场2<4)沿用第1轮且待测；B/C/D(返场≥4)归第2轮重测；B/C 标出离台提示"

c_info "第 2 轮填报 B/C/D 的重测整秒"
for pair in "$B:26" "$C:22" "$D:32"; do
  cid="${pair%%:*}"; sec="${pair##*:}"
  req PUT "/api/schedules/$SID/rounds/2/measurements/$cid" "{\"seconds\":$sec}"
  [ "$RESP_CODE" = "200" ] || { echo "填报失败: $RESP_BODY"; exit 1; }
  c_ok "第2轮 换装 #$cid 重测 ${sec}s"
done

# --------------------------------------------------------------------------- #
# 5. 填报规则：只收本轮负责项；同秒重报返回原记录；异秒退回
# --------------------------------------------------------------------------- #
c_warn "尝试向第 2 轮填报沿用项 A=#$A（应 409 拒绝，并指明去第 1 轮补报）"
req PUT "/api/schedules/$SID/rounds/2/measurements/$A" '{"seconds":7}'
echo "  HTTP $RESP_CODE：$(echo "$RESP_BODY" | jget '["detail"]')"
[ "$RESP_CODE" = "409" ] && c_ok "沿用项被正确拒绝" || { echo "期望 409"; exit 1; }

c_warn "第 2 轮 B=#$B 用相同秒数 26 重报（应返回原记录 replayed=true）"
req PUT "/api/schedules/$SID/rounds/2/measurements/$B" '{"seconds":26}'
echo "  HTTP $RESP_CODE replayed=$(echo "$RESP_BODY" | jget '["replayed"]') seconds=$(echo "$RESP_BODY" | jget '["seconds"]')"
[ "$RESP_CODE" = "200" ] && [ "$(echo "$RESP_BODY" | jget '["replayed"]')" = "True" ] && c_ok "同秒重报返回原记录"

c_warn "第 2 轮 B=#$B 用不同秒数 99 重报（应 409 退回，原值 26 保留）"
req PUT "/api/schedules/$SID/rounds/2/measurements/$B" '{"seconds":99}'
echo "  HTTP $RESP_CODE：$(echo "$RESP_BODY" | jget '["detail"]')"
[ "$RESP_CODE" = "409" ] && c_ok "异秒重报被退回" || { echo "期望 409"; exit 1; }

# --------------------------------------------------------------------------- #
# 6. 旧轮补报：向第 1 轮补 A 的实测 7s；沿用它的第 2 轮应立即查到
# --------------------------------------------------------------------------- #
c_info "旧轮补报：向第 1 轮补填 A=#$A 实测 7s"
req PUT "/api/schedules/$SID/rounds/1/measurements/$A" '{"seconds":7}'
[ "$RESP_CODE" = "200" ] || { show_resp; exit 1; }
c_ok "第 1 轮 A 补报完成（原记录首次写入）"

c_info "查询第 2 轮：A 应显示测量轮次=第1轮、7 秒、已实测（沿用传播）"
req GET "/api/schedules/$SID/rounds/2"
echo "$RESP_BODY" | python3 -c '
import sys,json
r=json.load(sys.stdin)
for it in r["items"]:
    print("  换装 #%s %s：测量轮次=第%s轮 秒数=%s [%s] responsible=%s" % (
      it["change_no"], it["actor"], it["measurement_round_no"],
      it["seconds"] if it["seconds"] is not None else "待测", it["status_text"], it["responsible"]))
'
A_LINE="$(echo "$RESP_BODY" | python3 -c '
import sys,json
r=json.load(sys.stdin)
a=[i for i in r["items"] if i["change_no"]=='"$A"'][0]
assert a["measurement_round_no"]==1 and a["seconds"]==7 and a["status"]=="measured"
print("OK")
')"
[ "$A_LINE" = "OK" ] && c_ok "旧轮补报已传播到沿用它的第 2 轮" || { echo "传播失败"; exit 1; }

# --------------------------------------------------------------------------- #
# 7. 再从第 2 轮选提示 #5 开第 3 轮，验证跨轮传递沿用（A->第1轮，B->第2轮）
# --------------------------------------------------------------------------- #
c_info "从第 2 轮选提示 #5 开第 3 轮（验证传递沿用）"
req POST "/api/schedules/$SID/rounds" '{"source_round_no":2,"start_cue":5}'
[ "$RESP_CODE" = "201" ] || { show_resp; exit 1; }
echo "$RESP_BODY" | python3 -c '
import sys,json
r=json.load(sys.stdin)
for it in r["items"]:
    print("  换装 #%s %s：%s 测量轮次=第%s轮 秒数=%s [%s]%s" % (
      it["change_no"], it["actor"],
      "本轮重测" if it["responsible"] else "沿用",
      it["measurement_round_no"],
      it["seconds"] if it["seconds"] is not None else "null", it["status_text"],
      " 【标出离台提示 #%s】" % it["exit_cue"] if it["exit_before_start"] else ""))
'
req PUT "/api/schedules/$SID/rounds/3/measurements/$C" '{"seconds":23}' >/dev/null || true
req PUT "/api/schedules/$SID/rounds/3/measurements/$D" '{"seconds":33}' >/dev/null || true
c_ok "第 3 轮 C/D 已重测填报（A 沿用第1轮=7s，B 沿用第2轮=26s）"

# --------------------------------------------------------------------------- #
# 8. 最终查询：轮次列表 + 三个轮次的测量轮次/秒数
# --------------------------------------------------------------------------- #
c_info "GET /api/schedules/$SID/rounds 轮次一览"
req GET "/api/schedules/$SID/rounds"
echo "$RESP_BODY" | jprint

cat <<EOF

============================================================
试跑完成。关键结果：
  排程 SID=$SID
  第1轮（首轮全测）：A=#$A=7s（补报）, B=#$B=25s, C=#$C=21s, D=#$D=31s
  第2轮（起点提示4，选自第1轮）：B/C/D 重测 26/22/32s；A 沿用第1轮=7s
  第3轮（起点提示5，选自第2轮）：C/D 重测 23/33s；A 追溯第1轮=7s，B 追溯第2轮=26s
  守卫验证：沿用项填报 409；同秒重报 replayed=true 返回原记录；异秒 409 退回。

重启后验证持久化：
  docker compose restart
  curl -s $BASE/api/schedules/$SID/rounds/2 | python3 -m json.tool
  （或再向任意本轮负责项补报，数据仍在。）
也可直接在 $BASE/docs 的 rounds 分组里按上面的 SID/轮号/换装号手工试跑。
============================================================
EOF
