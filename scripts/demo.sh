#!/usr/bin/env bash
# 巡展保养步骤单 API —— 全流程 curl 演示脚本
# 用法：
#   1) 启动服务：  docker compose up --build        （或 ./.venv/bin/uvicorn app.main:app --port 8000）
#   2) 另开终端：  bash scripts/demo.sh
# 可选：BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh
set -u

BASE_URL="${BASE_URL:-http://127.0.0.1:8000}"
TMP_DIR="$(mktemp -d /tmp/step-demo-XXXXXX)"
trap 'rm -rf "$TMP_DIR"' EXIT

GREEN='\033[32m'; CYAN='\033[36m'; YELLOW='\033[33m'; RED='\033[31m'; NC='\033[0m'

# call <标题> <方法> <路径> [JSON体]
call() {
  local title="$1" method="$2" path="$3" body="${4:-}"
  echo
  echo -e "${CYAN}────────────────────────────────────────────────────────────${NC}"
  echo -e "${GREEN}▶ ${title}${NC}"
  echo -e "  ${YELLOW}${method} ${BASE_URL}${path}${NC}"
  local args=(-sS -X "$method" "${BASE_URL}${path}" -o "${TMP_DIR}/resp.json" -w '%{http_code}')
  if [ -n "$body" ]; then
    args+=(-H 'Content-Type: application/json' --data "$body")
  fi
  local code
  code="$(curl "${args[@]}" 2>"${TMP_DIR}/curl.err")" || { cat "${TMP_DIR}/curl.err"; return 1; }
  echo -e "  ${YELLOW}HTTP ${code}${NC}"
  python3 - "${TMP_DIR}/resp.json" <<'PY'
import json, sys
p = sys.argv[1]
try:
    with open(p, encoding="utf-8") as f:
        data = json.load(f)
    print(json.dumps(data, ensure_ascii=False, indent=2)[:6000])
    if len(json.dumps(data, ensure_ascii=False)) > 6000:
        print("  ...（响应较长，已截断；完整内容见 /docs 或接口直接调用）")
except Exception:
    txt = open(p, encoding="utf-8", errors="replace").read()
    print(txt[:2000])
PY
  echo "$code" > "${TMP_DIR}/last.code"
}

# jget <python表达式(对json.load的d)>  从最近一次响应取值
jget() {
  python3 - "${TMP_DIR}/resp.json" "$1" <<'PY'
import json, sys
d = json.load(open(sys.argv[1], encoding="utf-8"))
print(eval(sys.argv[2], {"d": d}))  # noqa: S307  仅演示脚本内使用
PY
}

echo -e "${GREEN}巡展保养步骤单 API 演示  BASE=${BASE_URL}${NC}"
echo "交互文档：${BASE_URL}/docs"

call "0. 重置为演示种子数据（幂等，可反复运行）" POST /api/admin/reset '{"confirm": true}'

call "1. 健康检查" GET /api/health

call "2. 出厂批次（B01..B10，seq 用于闭区间）" GET /api/batches

call "3. 保养步骤目录（每步已配通用稿）" GET /api/steps

call "4. 展柜列表（CAB-201 → 批次 B05）" GET /api/cabinets

call "5. 现有步骤稿（4 份全批次通用稿）" GET /api/drafts

call "6. 按柜号 CAB-201 领取步骤单（柜批次 B05）" POST /api/orders \
  '{"cabinet_no":"CAB-201","note":"演示领单"}'
OID="$(jget 'd["id"]')"
echo -e "  ${GREEN}→ 步骤单 id=${OID}${NC}"

call "7. 报验 POWER 步骤，使用领单时的通用稿 D-POWER-G01" POST \
  "/api/orders/${OID}/items/POWER/report" \
  '{"draft_no":"D-POWER-G01","result":"pass","inspector":"王保养","note":"电源初检合格"}'

call "8. 报验 LIGHT 步骤（稍后验证它的进度不被更正影响）" POST \
  "/api/orders/${OID}/items/LIGHT/report" \
  '{"draft_no":"D-LIGHT-G01","result":"pass","inspector":"王保养"}'

call "9. 发布更正稿 CORR-DEMO-01：范围 B02~B08（含首尾），点名替代 D-POWER-G01" POST \
  /api/corrections \
  '{"draft_no":"CORR-DEMO-01","step_code":"POWER","title":"电源检查更正稿 01（B02-B08）",
    "content":"按更正要求增加漏电保护带载测试与红外测温。",
    "range_start_batch":"B02","range_end_batch":"B08",
    "replace_draft_nos":["D-POWER-G01"],"created_by":"保养主管"}'

call "10. 查看步骤单：POWER 已由 reported 转回 pending 并指向 CORR-DEMO-01；LIGHT 仍 reported" \
  GET "/api/orders/${OID}"

call "11. 按新稿 CORR-DEMO-01 重新报验 POWER" POST \
  "/api/orders/${OID}/items/POWER/report" \
  '{"draft_no":"CORR-DEMO-01","result":"pass","inspector":"王保养","note":"按更正稿复检"}'

call "12. 再发更正 CORR-DEMO-02：范围 B05~B10 也替代同一通用稿" POST \
  /api/corrections \
  '{"draft_no":"CORR-DEMO-02","step_code":"POWER","title":"电源检查更正稿 02（B05-B10）",
    "content":"B05 及以后批次改用新版接线工艺。",
    "range_start_batch":"B05","range_end_batch":"B10",
    "replace_draft_nos":["D-POWER-G01"],"created_by":"保养主管"}'

call "13. 查看步骤单：B05 落在两份更正交叠区，POWER 回到待验且 conflict，列出两份冲突稿号" \
  GET "/api/orders/${OID}"

call "14. 冲突态用 CORR-DEMO-01 报验 → 期望 409 step_not_reportable" POST \
  "/api/orders/${OID}/items/POWER/report" \
  '{"draft_no":"CORR-DEMO-01","inspector":"王保养"}'

call "15. 非法更正：范围 B01~B10 超出被替代稿 CORR-DEMO-01 的 B02~B08 → 期望 400，发布失败" POST \
  /api/corrections \
  '{"draft_no":"CORR-DEMO-BAD","step_code":"POWER","title":"越界更正（应失败）",
    "range_start_batch":"B01","range_end_batch":"B10",
    "replace_draft_nos":["CORR-DEMO-01"]}'

call "16. 再查步骤单：失败发布后原单与进度不变（POWER 仍为两份冲突）" \
  GET "/api/orders/${OID}"

call "17. 发布解冲突更正 CORR-DEMO-03：仅 B05，点名同时替代 CORR-DEMO-01 与 CORR-DEMO-02" POST \
  /api/corrections \
  '{"draft_no":"CORR-DEMO-03","step_code":"POWER","title":"电源定点终稿（仅 B05）",
    "content":"B05 批次以本稿为唯一作业依据。",
    "range_start_batch":"B05","range_end_batch":"B05",
    "replace_draft_nos":["CORR-DEMO-01","CORR-DEMO-02"],"created_by":"保养主管"}'

call "18. 冲突解除：POWER 恢复唯一稿 CORR-DEMO-03" GET "/api/orders/${OID}"

call "19. 按当下唯一稿 CORR-DEMO-03 报验 → 200" POST \
  "/api/orders/${OID}/items/POWER/report" \
  '{"draft_no":"CORR-DEMO-03","result":"pass","inspector":"王保养","note":"终稿核验通过"}'

call "20. 查看全部报验记录（只追加历史：旧稿记录均保留）" GET \
  "/api/orders/${OID}/records"

echo
echo -e "${GREEN}演示完成。打开 ${BASE_URL}/docs 可在 Swagger UI 中交互式复现以上每一步。${NC}"
