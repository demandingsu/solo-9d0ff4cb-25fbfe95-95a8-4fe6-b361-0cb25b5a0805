#!/usr/bin/env python3
"""端到端自测（FastAPI TestClient + 临时 SQLite）。

覆盖需求中的关键路径：
  A. 种子与 /docs、OpenAPI；
  B. 批次交叠：两份更正区间重叠 → 领单列出冲突稿号、暂停报验；
     闭区间首尾边界（B02/B08/B09/B10）与“范围级替代”（B08 仍冲突、B05 可解）；
  C. 更正合法性：越界 / 异步骤 / 缺稿 / 区间倒置 / 稿号重复 / 空清单 全部 4xx，
     且失败发布不新增稿、不动原单与进度（原子回滚）；
  D. 领单后换稿：已报验步骤随更正转回待验并换新稿；未涉及步骤保留进度；
     旧报验记录保留；旧稿号报验被拒；
  E. 已报验步骤再遇冲突 → 转回待验且暂停；再发“解冲突更正”恢复并可报验；
  F. SQLite 文件持久化：重启客户端后单据与报验记录仍在。

运行：
    .venv/bin/python tests/selftest.py
或容器内：
    python tests/selftest.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

PASS = 0
FAIL = 0
FAILURES: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        FAILURES.append(f"{name} | {detail}")
        print(f"  [FAIL] {name} -- {detail}")


def ok(resp, expected: int = 200) -> dict | None:
    check(f"HTTP {expected} {resp.request.method} {resp.url.path}",
          resp.status_code == expected, f"got {resp.status_code}: {resp.text[:400]}")
    try:
        return resp.json()
    except Exception:
        return None


def expect_error(resp, codes=(400, 409, 422), code: str | None = None) -> dict | None:
    good_status = resp.status_code in codes
    body = {}
    try:
        body = resp.json()
    except Exception:
        pass
    err = body.get("error") if isinstance(body, dict) else None
    err_code = err.get("code") if isinstance(err, dict) else None
    good_code = (code is None) or (err_code == code)
    check(f"预期错误 {codes}{' code=' + code if code else ''} "
          f"{resp.request.method} {resp.url.path}",
          good_status and good_code,
          f"status={resp.status_code} code={err_code} body={resp.text[:400]}")
    return body


@contextmanager
def fresh_client():
    tmp = tempfile.mkdtemp(prefix="step-selftest-")
    os.environ["STEP_DB_PATH"] = str(Path(tmp) / "selftest.db")
    with TestClient(app) as client:
        yield client, Path(os.environ["STEP_DB_PATH"])


def power_of(client: TestClient, cabinet_no: str) -> dict:
    data = client.get(f"/api/cabinets/{cabinet_no}/resolution").json()
    return next(i for i in data["items"] if i["step_code"] == "POWER")


def item_of(order: dict, step: str) -> dict:
    return next(i for i in order["items"] if i["step_code"] == step)


# ---------------------------------------------------------------------------
# 场景 0：冒烟与种子
# ---------------------------------------------------------------------------

def scenario_smoke() -> None:
    print("\n== 场景 0：服务、/docs 与种子数据 ==")
    with fresh_client() as (c, db_path):
        check("SQLite 文件由应用创建", db_path.exists())

        r = c.get("/docs")
        check("GET /docs → 200 且为 Swagger 页面",
              r.status_code == 200 and "swagger" in r.text.lower(),
              f"status={r.status_code}")

        r = c.get("/openapi.json")
        spec = ok(r, 200)
        paths = set(spec["paths"].keys()) if spec else set()
        for p in ("/api/corrections", "/api/orders",
                  "/api/orders/{order_id}/items/{step_code}/report",
                  "/api/admin/reset"):
            check(f"OpenAPI 包含路径 {p}", p in paths)

        h = ok(c.get("/api/health"), 200)
        check("health status=ok", bool(h and h.get("status") == "ok"), str(h))

        batches = ok(c.get("/api/batches"), 200) or []
        check("种子批次 10 个 (B01..B10)", len(batches) == 10, f"n={len(batches)}")
        check("B05 序号=5（闭区间比较基准）",
              any(b["code"] == "B05" and b["seq"] == 5 for b in batches))

        steps = ok(c.get("/api/steps"), 200) or []
        check("步骤目录 4 步且顺序正确",
              [s["code"] for s in steps] == ["POWER", "LIGHT", "GLASS", "CLIMATE"],
              str([s["code"] for s in steps]))

        cabinets = ok(c.get("/api/cabinets"), 200) or []
        c201 = next((x for x in cabinets if x["cabinet_no"] == "CAB-201"), None)
        check("种子展柜 CAB-201 属于批次 B05",
              bool(c201 and c201["batch_code"] == "B05"), str(c201))

        drafts = ok(c.get("/api/drafts"), 200) or []
        generic = [d for d in drafts if d["kind"] == "generic"]
        check("每步 1 份通用稿（共 4 份，范围不限）",
              len(generic) == 4
              and all(d["range_start_batch"] is None and d["range_end_batch"] is None
                      for d in generic),
              f"n={len(generic)}")


# ---------------------------------------------------------------------------
# 场景 1：批次交叠、边界、领单冲突、失败原子、解冲突
# ---------------------------------------------------------------------------

def scenario_overlap() -> None:
    print("\n== 场景 1：批次交叠 / 闭区间边界 / 领单冲突 / 失败回滚 / 解冲突 ==")
    with fresh_client() as (c, _):
        for no, batch in [("T-OV-1", "B01"), ("T-OV-2", "B02"), ("T-OV-3", "B03"),
                          ("T-OV-5", "B05"), ("T-OV-8", "B08"),
                          ("T-OV-9", "B09"), ("T-OV-10", "B10")]:
            ok(c.post("/api/cabinets", json={"cabinet_no": no, "batch_code": batch}), 201)

        # 第一份更正：B02..B08 替代通用稿（通用稿范围无限，满足包含关系）
        r = c.post("/api/corrections", json={
            "draft_no": "T-C1", "step_code": "POWER",
            "title": "交叠更正一（B02-B08）", "content": "C1",
            "range_start_batch": "B02", "range_end_batch": "B08",
            "replace_draft_nos": ["D-POWER-G01"], "created_by": "selftest",
        })
        j1 = ok(r, 201)
        check("更正 T-C1 落库为 correction 稿",
              bool(j1 and j1["draft"]["kind"] == "correction"))
        check("T-C1 记录 1 条范围级替代",
              bool(j1 and len(j1["replaced"]) == 1
                    and j1["replaced"][0]["old_draft_no"] == "D-POWER-G01"
                    and j1["replaced"][0]["range_start_batch"] == "B02"
                    and j1["replaced"][0]["range_end_batch"] == "B08"),
              str(j1))

        # 仅 C1 时的边界语义
        st = power_of(c, "T-OV-2")
        check("闭区间含首：B02 → 唯一 T-C1",
              st["state"] == "unique" and st["draft_no"] == "T-C1", str(st))
        st = power_of(c, "T-OV-8")
        check("闭区间含尾：B08 → 唯一 T-C1",
              st["state"] == "unique" and st["draft_no"] == "T-C1", str(st))
        st = power_of(c, "T-OV-5")
        check("区间内 B05 → 唯一 T-C1",
              st["state"] == "unique" and st["draft_no"] == "T-C1", str(st))
        st = power_of(c, "T-OV-9")
        check("区间外 B09 → 通用稿 D-POWER-G01 仍有效",
              st["state"] == "unique" and st["draft_no"] == "D-POWER-G01", str(st))
        st = power_of(c, "T-OV-1")
        check("区间外 B01 → 通用稿 D-POWER-G01 仍有效",
              st["state"] == "unique" and st["draft_no"] == "D-POWER-G01", str(st))

        # 第二份更正：B05..B10 也替代同一通用稿 → 区间 B05..B08 两份更正交叠
        r = c.post("/api/corrections", json={
            "draft_no": "T-C2", "step_code": "POWER",
            "title": "交叠更正二（B05-B10）", "content": "C2",
            "range_start_batch": "B05", "range_end_batch": "B10",
            "replace_draft_nos": ["D-POWER-G01"], "created_by": "selftest",
        })
        ok(r, 201)

        st = power_of(c, "T-OV-5")
        check("交叠区 B05 → conflict 且列出 T-C1/T-C2（排序）",
              st["state"] == "conflict" and st["draft_nos"] == ["T-C1", "T-C2"], str(st))
        st = power_of(c, "T-OV-8")
        check("端点交叠 B08（C1 尾 + C2 首）→ conflict",
              st["state"] == "conflict" and st["draft_nos"] == ["T-C1", "T-C2"], str(st))
        st = power_of(c, "T-OV-2")
        check("非交叠 B02 → 仍唯一 T-C1",
              st["state"] == "unique" and st["draft_no"] == "T-C1", str(st))
        st = power_of(c, "T-OV-9")
        check("非交叠 B09 → 唯一 T-C2",
              st["state"] == "unique" and st["draft_no"] == "T-C2", str(st))
        st = power_of(c, "T-OV-10")
        check("闭区间含尾 B10 → 唯一 T-C2",
              st["state"] == "unique" and st["draft_no"] == "T-C2", str(st))
        st = power_of(c, "T-OV-1")
        check("B01 不受两份更正影响 → 通用稿",
              st["state"] == "unique" and st["draft_no"] == "D-POWER-G01", str(st))
        res5 = c.get("/api/cabinets/T-OV-5/resolution").json()
        g = next(i for i in res5["items"] if i["step_code"] == "GLASS")
        check("同柜其他步骤（GLASS）不受 POWER 交叠影响",
              g["state"] == "unique" and g["draft_no"] == "D-GLASS-G01", str(g))

        # 领单：冲突步落为 pending + conflict 并带冲突稿号
        order = ok(c.post("/api/orders", json={"cabinet_no": "T-OV-5",
                                               "note": "交叠自测单"}), 201)
        oid = order["id"]
        p = item_of(order, "POWER")
        check("领单后 POWER status=pending（待验）", p["status"] == "pending", str(p))
        check("领单后 POWER resolve_state=conflict", p["resolve_state"] == "conflict", str(p))
        check("冲突稿号 = [T-C1, T-C2]", p["conflict_draft_nos"] == ["T-C1", "T-C2"], str(p))
        check("冲突步 can_report=false（暂停报验）", p["can_report"] is False, str(p))
        l = item_of(order, "LIGHT")
        check("无冲突步骤 LIGHT 取通用稿且可报验",
              l["resolve_state"] == "unique"
              and l["active_draft_no"] == "D-LIGHT-G01" and l["can_report"] is True, str(l))

        # 冲突态报验一律拒收
        r = c.post(f"/api/orders/{oid}/items/POWER/report",
                   json={"draft_no": "T-C1"})
        body = expect_error(r, code="step_not_reportable")
        check("409 响应回列当下冲突稿号",
              bool(body and body["error"]["resolution"]["draft_nos"] == ["T-C1", "T-C2"]),
              str(body))
        expect_error(c.post(f"/api/orders/{oid}/items/POWER/report",
                            json={"draft_no": "D-POWER-G01"}),
                     code="step_not_reportable")

        # 其他步骤正常报验
        r = c.post(f"/api/orders/{oid}/items/LIGHT/report",
                   json={"draft_no": "D-LIGHT-G01", "inspector": "自测员",
                         "result": "pass", "note": "照明正常"})
        rep = ok(r, 200)
        check("LIGHT 报验记录稿号正确",
              bool(rep and rep["record"]["draft_no"] == "D-LIGHT-G01"
                    and rep["record"]["inspector"] == "自测员"))

        # ---- 失败发布：记录快照后逐个非法发布 ----
        drafts_before = len(c.get("/api/drafts").json())
        recs_before = len(c.get(f"/api/orders/{oid}/records").json()["records"])

        expect_error(c.post("/api/corrections", json={
            "draft_no": "T-BAD-SCOPE", "step_code": "POWER", "title": "越界",
            "range_start_batch": "B01", "range_end_batch": "B10",
            "replace_draft_nos": ["T-C1"]}),
            code="range_outside_replaced")  # T-C1 适用 B02..B08

        expect_error(c.post("/api/corrections", json={
            "draft_no": "T-BAD-STEP", "step_code": "POWER", "title": "异步骤",
            "range_start_batch": "B03", "range_end_batch": "B04",
            "replace_draft_nos": ["D-LIGHT-G01"]}),
            code="step_mismatch")

        expect_error(c.post("/api/corrections", json={
            "draft_no": "T-BAD-MISSING", "step_code": "POWER", "title": "缺稿",
            "range_start_batch": "B03", "range_end_batch": "B04",
            "replace_draft_nos": ["GHOST-DRAFT"]}),
            code="draft_not_found")

        expect_error(c.post("/api/corrections", json={
            "draft_no": "T-BAD-RANGE", "step_code": "POWER", "title": "倒置区间",
            "range_start_batch": "B09", "range_end_batch": "B02",
            "replace_draft_nos": ["D-POWER-G01"]}),
            code="invalid_range")

        expect_error(c.post("/api/corrections", json={
            "draft_no": "T-C1", "step_code": "POWER", "title": "稿号重复",
            "range_start_batch": "B03", "range_end_batch": "B04",
            "replace_draft_nos": ["D-POWER-G01"]}),
            code="draft_no_exists")

        expect_error(c.post("/api/corrections", json={
            "draft_no": "T-BAD-EMPTY", "step_code": "POWER", "title": "空清单",
            "range_start_batch": "B01", "range_end_batch": "B02",
            "replace_draft_nos": []}),
            codes=(422,))

        drafts_after = c.get("/api/drafts").json()
        check("6 次失败发布后稿库数量不变（原子回滚）",
              len(drafts_after) == drafts_before,
              f"before={drafts_before} after={len(drafts_after)}")
        check("失败稿号均未落库",
              all(d["draft_no"] not in {"T-BAD-SCOPE", "T-BAD-STEP",
                                        "T-BAD-MISSING", "T-BAD-RANGE",
                                        "T-BAD-EMPTY"}
                  for d in drafts_after))
        recs_after = c.get(f"/api/orders/{oid}/records").json()["records"]
        check("失败发布后报验记录数量不变", len(recs_after) == recs_before,
              f"before={recs_before} after={len(recs_after)}")

        order_now = c.get(f"/api/orders/{oid}").json()
        p_now = item_of(order_now, "POWER")
        l_now = item_of(order_now, "LIGHT")
        check("失败发布沿用原单：POWER 仍为 [T-C1,T-C2] 冲突",
              p_now["resolve_state"] == "conflict"
              and p_now["conflict_draft_nos"] == ["T-C1", "T-C2"], str(p_now))
        check("失败发布沿用进度：LIGHT 仍 reported",
              l_now["status"] == "reported"
              and l_now["reported_draft_no"] == "D-LIGHT-G01", str(l_now))

        # ---- 解冲突更正：仅 B05 同时点名替代 T-C1 与 T-C2 ----
        r = c.post("/api/corrections", json={
            "draft_no": "T-C3", "step_code": "POWER",
            "title": "定点解冲突更正（仅 B05）", "content": "C3",
            "range_start_batch": "B05", "range_end_batch": "B05",
            "replace_draft_nos": ["T-C1", "T-C2"], "created_by": "selftest",
        })
        j3 = ok(r, 201)
        chg = [x for x in j3["changes"]
               if x["order_id"] == oid and x["step_code"] == "POWER"]
        check("发布 T-C3 的重算明细包含本单 POWER：conflict→unique/T-C3",
              len(chg) == 1 and chg[0]["from_resolve_state"] == "conflict"
              and chg[0]["to_resolve_state"] == "unique"
              and chg[0]["active_draft_no"] == "T-C3", str(j3["changes"]))

        order3 = c.get(f"/api/orders/{oid}").json()
        p3 = item_of(order3, "POWER")
        check("领单冲突项恢复唯一稿 T-C3 且可报验",
              p3["status"] == "pending" and p3["resolve_state"] == "unique"
              and p3["active_draft_no"] == "T-C3" and p3["can_report"] is True, str(p3))

        st8 = power_of(c, "T-OV-8")
        check("范围级替代语义：T-C3 只管 B05；B08 处 T-C1/T-C2 仍冲突",
              st8["state"] == "conflict" and st8["draft_nos"] == ["T-C1", "T-C2"], str(st8))
        st5 = power_of(c, "T-OV-5")
        check("B05 当下唯一稿为 T-C3",
              st5["state"] == "unique" and st5["draft_no"] == "T-C3", str(st5))

        expect_error(c.post(f"/api/orders/{oid}/items/POWER/report",
                            json={"draft_no": "T-C1"}),
                     code="draft_mismatch")
        r = c.post(f"/api/orders/{oid}/items/POWER/report",
                   json={"draft_no": "T-C3", "inspector": "自测员"})
        ok(r, 200)
        order4 = c.get(f"/api/orders/{oid}").json()
        p4 = item_of(order4, "POWER")
        check("按当下唯一 T-C3 报验后 POWER=reported",
              p4["status"] == "reported" and p4["reported_draft_no"] == "T-C3", str(p4))

        # 普通批次稿与批次录入接口
        ok(c.post("/api/batches", json={"code": "B11", "seq": 11, "label": "新增批次"}), 201)
        expect_error(c.post("/api/batches", json={"code": "B11", "seq": 12}),
                     code="batch_exists")
        ok(c.post("/api/drafts", json={
            "draft_no": "T-PLAIN-B06", "step_code": "POWER",
            "title": "普通批次稿 B06-B07", "content": "plain",
            "range_start_batch": "B06", "range_end_batch": "B07",
            "kind": "scoped"}), 201)


# ---------------------------------------------------------------------------
# 场景 2：领单后换稿、进度保留、再冲突、失败沿用、持久化
# ---------------------------------------------------------------------------

def scenario_swap_and_persist() -> None:
    print("\n== 场景 2：领单后换稿 / 已报验转回待验 / 其余保留 / 再冲突 / 持久化 ==")
    with fresh_client() as (c, db_path):
        ok(c.post("/api/cabinets", json={"cabinet_no": "T-SWAP", "batch_code": "B03"}), 201)
        order = ok(c.post("/api/orders", json={"cabinet_no": "T-SWAP"}), 201)
        oid = order["id"]
        p0 = item_of(order, "POWER")
        l0 = item_of(order, "LIGHT")
        check("领单时 POWER/LIGHT 均取通用稿",
              p0["active_draft_no"] == "D-POWER-G01"
              and l0["active_draft_no"] == "D-LIGHT-G01", str(order))

        r = c.post(f"/api/orders/{oid}/items/POWER/report",
                   json={"draft_no": "D-POWER-G01", "inspector": "张三",
                         "result": "pass", "note": "电源初检合格"})
        ok(r, 200)
        r = c.post(f"/api/orders/{oid}/items/LIGHT/report",
                   json={"draft_no": "D-LIGHT-G01", "inspector": "李四"})
        ok(r, 200)
        recs = c.get(f"/api/orders/{oid}/records").json()["records"]
        check("两份报验记录落库", len(recs) == 2, f"n={len(recs)}")

        # 更正 S1：B01..B05 替代 POWER 通用稿（柜 T-SWAP 在 B03）
        r = c.post("/api/corrections", json={
            "draft_no": "S-POWER-S1", "step_code": "POWER",
            "title": "电源更正稿 S1（B01-B05）", "content": "新作业要求",
            "range_start_batch": "B01", "range_end_batch": "B05",
            "replace_draft_nos": ["D-POWER-G01"], "created_by": "保养主管",
        })
        j1 = ok(r, 201)
        changes = j1["changes"]
        chg_p = [x for x in changes if x["step_code"] == "POWER"]
        check("发布后仅 POWER 一项发生重算变化（共 1 条）",
              len(changes) == 1 and changes[0]["step_code"] == "POWER", str(changes))
        check("已报验 POWER 换稿：reported→pending 且新稿 S1",
              chg_p[0]["from_status"] == "reported"
              and chg_p[0]["to_status"] == "pending"
              and chg_p[0]["to_resolve_state"] == "unique"
              and chg_p[0]["active_draft_no"] == "S-POWER-S1", str(chg_p[0]))

        order = c.get(f"/api/orders/{oid}").json()
        p = item_of(order, "POWER")
        l = item_of(order, "LIGHT")
        check("POWER 已转回待验并指向新稿 S1",
              p["status"] == "pending" and p["resolve_state"] == "unique"
              and p["active_draft_no"] == "S-POWER-S1", str(p))
        check("POWER 最近报验稿号保留为旧稿 D-POWER-G01（历史可追溯）",
              p["reported_draft_no"] == "D-POWER-G01", str(p))
        check("其余步骤 LIGHT 保留 reported 进度",
              l["status"] == "reported"
              and l["reported_draft_no"] == "D-LIGHT-G01", str(l))

        recs = c.get(f"/api/orders/{oid}/records").json()["records"]
        check("旧报验记录仍在（不被更正删除）",
              len(recs) == 2 and recs[0]["draft_no"] == "D-POWER-G01"
              and recs[0]["inspector"] == "张三", str(recs))

        # 旧稿号报验必须被拒
        expect_error(c.post(f"/api/orders/{oid}/items/POWER/report",
                            json={"draft_no": "D-POWER-G01"}),
                     code="draft_mismatch")
        # 新稿报验通过
        r = c.post(f"/api/orders/{oid}/items/POWER/report",
                   json={"draft_no": "S-POWER-S1", "inspector": "张三",
                         "note": "按更正稿复检"})
        ok(r, 200)
        recs = c.get(f"/api/orders/{oid}/records").json()["records"]
        check("按新稿报验后记录增至 3 条，最新稿号 S1",
              len(recs) == 3 and recs[-1]["draft_no"] == "S-POWER-S1", str(recs))

        # 再制造交叠：S2 区间 B03..B04 也替代通用稿 → B03 处 S1/S2 并存
        r = c.post("/api/corrections", json={
            "draft_no": "S-POWER-S2", "step_code": "POWER",
            "title": "电源交叠稿 S2（B03-B04）",
            "range_start_batch": "B03", "range_end_batch": "B04",
            "replace_draft_nos": ["D-POWER-G01"],
        })
        j2 = ok(r, 201)
        chg = [x for x in j2["changes"]
               if x["order_id"] == oid and x["step_code"] == "POWER"][0]
        check("已报验(S1)步骤遇冲突：reported→pending 且 resolve=conflict",
              chg["from_status"] == "reported" and chg["to_status"] == "pending"
              and chg["to_resolve_state"] == "conflict"
              and chg["conflict_draft_nos"] == ["S-POWER-S1", "S-POWER-S2"],
              str(chg))

        order = c.get(f"/api/orders/{oid}").json()
        p = item_of(order, "POWER")
        check("单据上 POWER 已转回待验但处于冲突暂停",
              p["status"] == "pending" and p["resolve_state"] == "conflict"
              and p["conflict_draft_nos"] == ["S-POWER-S1", "S-POWER-S2"]
              and p["can_report"] is False
              and p["reported_draft_no"] == "S-POWER-S1", str(p))
        expect_error(c.post(f"/api/orders/{oid}/items/POWER/report",
                            json={"draft_no": "S-POWER-S1"}),
                     code="step_not_reportable")

        # 冲突期间一次失败发布（范围超出 S1 的 B01..B05）→ 原单与进度不变
        expect_error(c.post("/api/corrections", json={
            "draft_no": "S-BAD", "step_code": "POWER", "title": "失败发布",
            "range_start_batch": "B01", "range_end_batch": "B09",
            "replace_draft_nos": ["S-POWER-S1"]}),
            code="range_outside_replaced")
        order = c.get(f"/api/orders/{oid}").json()
        p = item_of(order, "POWER")
        check("失败发布后冲突稿集合不变",
              p["resolve_state"] == "conflict"
              and p["conflict_draft_nos"] == ["S-POWER-S1", "S-POWER-S2"], str(p))
        check("失败发布后报验记录仍为 3 条",
              len(c.get(f"/api/orders/{oid}/records").json()["records"]) == 3)

        # 解冲突 S3：B03 单点替代 S1 与 S2
        r = c.post("/api/corrections", json={
            "draft_no": "S-POWER-S3", "step_code": "POWER",
            "title": "电源定点终稿 S3（仅 B03）",
            "range_start_batch": "B03", "range_end_batch": "B03",
            "replace_draft_nos": ["S-POWER-S1", "S-POWER-S2"],
        })
        ok(r, 201)
        order = c.get(f"/api/orders/{oid}").json()
        p = item_of(order, "POWER")
        check("S3 发布后 POWER 恢复唯一 S3",
              p["resolve_state"] == "unique" and p["active_draft_no"] == "S-POWER-S3"
              and p["status"] == "pending" and p["can_report"] is True, str(p))
        r = c.post(f"/api/orders/{oid}/items/POWER/report",
                   json={"draft_no": "S-POWER-S3", "inspector": "张三"})
        ok(r, 200)
        check("S3 报验成功，记录共 4 条",
              len(c.get(f"/api/orders/{oid}/records").json()["records"]) == 4)

        # ---- 持久化：新客户端打开同一个 SQLite 文件 ----
        check("自测数据库文件存在且非空", db_path.exists() and db_path.stat().st_size > 0)
        with TestClient(app) as c2:
            r = c2.get(f"/api/orders/{oid}")
            order2 = ok(r, 200)
            p2 = item_of(order2, "POWER")
            l2 = item_of(order2, "LIGHT")
            check("重启客户端后单据仍在：POWER=reported/S-POWER-S3",
                  p2["status"] == "reported"
                  and p2["reported_draft_no"] == "S-POWER-S3", str(p2))
            check("重启后 LIGHT 进度保留",
                  l2["status"] == "reported"
                  and l2["reported_draft_no"] == "D-LIGHT-G01", str(l2))
            recs2 = c2.get(f"/api/orders/{oid}/records").json()["records"]
            check("重启后 4 条报验记录完整", len(recs2) == 4, f"n={len(recs2)}")
            nos = {d["draft_no"] for d in c2.get("/api/drafts").json()}
            check("重启后更正稿 S1/S2/S3 均在稿库",
                  {"S-POWER-S1", "S-POWER-S2", "S-POWER-S3"} <= nos, str(sorted(nos)))


def scenario_plain_draft_and_consistency() -> None:
    print("\n== 场景 3：普通稿发稿联动重算 / 失败原子 / 列表读一致性 ==")
    with fresh_client() as (c, _):
        ok(c.post("/api/cabinets", json={"cabinet_no": "T-PD", "batch_code": "B05"}), 201)
        # 同柜两张单，验证一次列表查询中两单始终对应同一份已生效状态
        o1 = ok(c.post("/api/orders", json={"cabinet_no": "T-PD"}), 201)["id"]
        o2 = ok(c.post("/api/orders", json={"cabinet_no": "T-PD"}), 201)["id"]

        r = c.post(f"/api/orders/{o1}/items/POWER/report",
                   json={"draft_no": "D-POWER-G01", "inspector": "自测"})
        ok(r, 200)
        recs_before = len(c.get(f"/api/orders/{o1}/records").json()["records"])
        drafts_before = len(c.get("/api/drafts").json())

        # 普通批次稿 B04-B06 覆盖本柜 B05，与通用稿交叠 -> 冲突
        r = c.post("/api/drafts", json={
            "draft_no": "T-PD-S1", "step_code": "POWER",
            "title": "普通批次稿 B04-B06", "content": "plain",
            "range_start_batch": "B04", "range_end_batch": "B06",
            "kind": "scoped", "created_by": "selftest",
        })
        j = ok(r, 201)
        check("普通稿发布响应带重算明细 changes",
              bool(j and j.get("changes_count", 0) >= 1), str(j))
        chg = [x for x in j["changes"] if x["order_id"] == o1 and x["step_code"] == "POWER"]
        check("已报验 POWER 因普通稿冲突：reported→pending/conflict",
              len(chg) == 1 and chg[0]["from_status"] == "reported"
              and chg[0]["to_status"] == "pending"
              and chg[0]["to_resolve_state"] == "conflict"
              and chg[0]["conflict_draft_nos"] == ["D-POWER-G01", "T-PD-S1"],
              str(chg))

        # 两张单都必须立刻反映同一份冲突状态（不允许一单一新稿、一单旧稿）
        for oid in (o1, o2):
            d = c.get(f"/api/orders/{oid}").json()
            p = item_of(d, "POWER")
            check(f"单 {oid} POWER 退回待验且列出冲突稿号",
                  p["status"] == "pending" and p["resolve_state"] == "conflict"
                  and p["conflict_draft_nos"] == ["D-POWER-G01", "T-PD-S1"]
                  and p["can_report"] is False, str(p))
            check(f"单 {oid} 汇总与明细一致（conflict=1, reported 不含 POWER）",
                  d["summary"]["conflict"] == 1
                  and sum(1 for i in d["items"]
                          if i["resolve_state"] == "conflict") == d["summary"]["conflict"]
                  and sum(1 for i in d["items"]
                          if i["status"] == "reported") == d["summary"]["reported"],
                  str(d["summary"]))

        # 报验记录与历史指针保留
        check("冲突后报验记录条数不变",
              len(c.get(f"/api/orders/{o1}/records").json()["records"]) == recs_before)
        p = item_of(c.get(f"/api/orders/{o1}").json(), "POWER")
        check("reported_draft_no 历史指针保留为 D-POWER-G01",
              p["reported_draft_no"] == "D-POWER-G01", str(p))

        # 列表接口：同柜两单解析结果必须完全一致
        lst = c.get("/api/orders?cabinet_no=T-PD").json()
        by_id = {o["id"]: item_of(o, "POWER") for o in lst}
        check("列表中同柜两单 POWER 状态一致（同一份已生效状态）",
              by_id[o1]["resolve_state"] == by_id[o2]["resolve_state"] == "conflict"
              and by_id[o1]["conflict_draft_nos"] == by_id[o2]["conflict_draft_nos"]
              == ["D-POWER-G01", "T-PD-S1"], str(by_id))
        for o in lst:
            calc_rep = sum(1 for i in o["items"] if i["status"] == "reported")
            check(f"列表单 {o['id']} 汇总 reported 与明细一致",
                  calc_rep == o["summary"]["reported"], str(o["summary"]))

        # 冲突态报验被 409 拦截并回列稿号
        body = expect_error(
            c.post(f"/api/orders/{o1}/items/POWER/report",
                   json={"draft_no": "D-POWER-G01"}),
            code="step_not_reportable")
        check("普通稿冲突 409 回列两份稿号",
              bool(body and body["error"]["resolution"]["draft_nos"]
                   == ["D-POWER-G01", "T-PD-S1"]), str(body))

        # 未受影响步骤（LIGHT）进度保留
        r = c.post(f"/api/orders/{o1}/items/LIGHT/report",
                   json={"draft_no": "D-LIGHT-G01", "inspector": "自测"})
        ok(r, 200)
        r = c.post("/api/drafts", json={
            "draft_no": "T-PD-GLASS", "step_code": "GLASS",
            "title": "玻璃普通稿 B01-B02（不影响 B05 柜）",
            "range_start_batch": "B01", "range_end_batch": "B02",
            "kind": "scoped"})
        ok(r, 201)
        l = item_of(c.get(f"/api/orders/{o1}").json(), "LIGHT")
        check("不涉及本柜批次的普通稿：LIGHT 报验进度保留 reported",
              l["status"] == "reported" and l["reported_draft_no"] == "D-LIGHT-G01", str(l))

        # ---- 普通稿发布失败（稿号重复 409）原子回滚：原稿与原进度不变 ----
        expect_error(c.post("/api/drafts", json={
            "draft_no": "T-PD-S1", "step_code": "POWER",
            "title": "重复稿号应失败",
            "range_start_batch": "B01", "range_end_batch": "B02",
            "kind": "scoped"}), code="draft_no_exists")
        # 此前成功新增 T-PD-S1 与 T-PD-GLASS 两份；失败稿不得落库
        check("失败后稿库数量不变（失败稿未落库）",
              len(c.get("/api/drafts").json()) == drafts_before + 2)
        p = item_of(c.get(f"/api/orders/{o1}").json(), "POWER")
        check("失败后原冲突状态与稿号集合不变",
              p["resolve_state"] == "conflict"
              and p["conflict_draft_nos"] == ["D-POWER-G01", "T-PD-S1"], str(p))

        # ---- 普通稿不覆盖本柜批次：不改变该单解析，既有进度保留 ----
        ok(c.post("/api/cabinets", json={"cabinet_no": "T-PD2", "batch_code": "B09"}), 201)
        o3 = ok(c.post("/api/orders", json={"cabinet_no": "T-PD2"}), 201)["id"]
        ok(c.post(f"/api/orders/{o3}/items/CLIMATE/report",
                  json={"draft_no": "D-CLIMATE-G01"}), 200)
        # 普通稿范围 B08-B10 覆盖 B09 -> 与全批次通用稿在 B09 交叠冲突
        r = c.post("/api/drafts", json={
            "draft_no": "T-PD-CLIM", "step_code": "CLIMATE",
            "title": "温湿度普通稿 B08-B10（覆盖 B09，与通用稿交叠）",
            "range_start_batch": "B08", "range_end_batch": "B10",
            "kind": "scoped"})
        j = ok(r, 201)
        chg = [x for x in j["changes"] if x["order_id"] == o3 and x["step_code"] == "CLIMATE"]
        check("已报验 CLIMATE 被普通稿冲突：reported→pending/conflict 并列稿号",
              len(chg) == 1 and chg[0]["from_status"] == "reported"
              and chg[0]["to_status"] == "pending"
              and chg[0]["to_resolve_state"] == "conflict"
              and chg[0]["conflict_draft_nos"] == ["D-CLIMATE-G01", "T-PD-CLIM"], str(chg))
        cl = item_of(c.get(f"/api/orders/{o3}").json(), "CLIMATE")
        check("冲突后 can_report=false 且历史报验指针保留",
              cl["can_report"] is False and cl["status"] == "pending"
              and cl["reported_draft_no"] == "D-CLIMATE-G01", str(cl))
        # 冲突期间任一份稿报验都被 step_not_reportable 拦截
        expect_error(c.post(f"/api/orders/{o3}/items/CLIMATE/report",
                            json={"draft_no": "D-CLIMATE-G01"}),
                     code="step_not_reportable")
        expect_error(c.post(f"/api/orders/{o3}/items/CLIMATE/report",
                            json={"draft_no": "T-PD-CLIM"}),
                     code="step_not_reportable")
        recs = c.get(f"/api/orders/{o3}/records").json()["records"]
        check("冲突拒收不新增报验记录，原记录保留",
              len(recs) == 1 and recs[0]["draft_no"] == "D-CLIMATE-G01", str(recs))

        # 范围完全不涉及 B09 的普通稿（B01-B02）不得影响该单
        r = c.post("/api/drafts", json={
            "draft_no": "T-PD-CLIM-FAR", "step_code": "CLIMATE",
            "title": "温湿度普通稿 B01-B02（不覆盖 B09）",
            "range_start_batch": "B01", "range_end_batch": "B02",
            "kind": "scoped"})
        ok(r, 201)
        cl = item_of(c.get(f"/api/orders/{o3}").json(), "CLIMATE")
        check("不覆盖本柜批次的普通稿不改变冲突集合",
              cl["resolve_state"] == "conflict"
              and cl["conflict_draft_nos"] == ["D-CLIMATE-G01", "T-PD-CLIM"], str(cl))


def scenario_legacy_upgrade() -> None:
    print("\n== 场景 4：旧库升级——纠正失真条目并保留报验记录/未受影响进度 ==")
    import sqlite3

    tmp = tempfile.mkdtemp(prefix="step-upgrade-")
    db_path = Path(tmp) / "legacy.db"
    os.environ["STEP_DB_PATH"] = str(db_path)

    # 第一步：用当前应用建一个“正常”库——领单并按通用稿报验
    with TestClient(app) as c:
        c.post("/api/admin/reset")
        oid = c.post("/api/orders",
                     json={"cabinet_no": "CAB-201"}).json()["id"]  # B05
        ok(c.post(f"/api/orders/{oid}/items/POWER/report",
                  json={"draft_no": "D-POWER-G01", "inspector": "旧库员"}), 200)
        ok(c.post(f"/api/orders/{oid}/items/LIGHT/report",
                  json={"draft_no": "D-LIGHT-G01", "inspector": "旧库员"}), 200)
        recs_before = c.get(f"/api/orders/{oid}/records").json()["records"]

    # 第二步：模拟“旧版本”行为——直接插入普通批次稿（不重算订单），
    # 制造 reported/unique 的失真快照（旧版本 create_plain_draft 的效果）。
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    b04 = conn.execute("SELECT seq FROM batches WHERE code='B04'").fetchone()[0]
    b06 = conn.execute("SELECT seq FROM batches WHERE code='B06'").fetchone()[0]
    conn.execute(
        """INSERT INTO drafts(draft_no, step_code, kind, title, content,
                              range_start_seq, range_end_seq, created_by)
           VALUES (?, 'POWER', 'scoped', ?, 'legacy-plain', ?, ?, 'legacy')""",
        ("LEGACY-PLAIN-01", "旧版本普通稿 B04-B06", b04, b06),
    )
    conn.commit()
    # 确认失真：条目仍 reported/unique 指向通用稿，但实际已两稿冲突
    row = conn.execute(
        "SELECT status, resolve_state, active_draft_no FROM order_items "
        "WHERE order_id=? AND step_code='POWER'", (oid,)).fetchone()
    check("升级前构造出失真快照（reported/unique 旧稿）",
          row["status"] == "reported" and row["resolve_state"] == "unique"
          and row["active_draft_no"] == "D-POWER-G01", str(dict(row)))
    conn.close()

    # 第三步：重新启动应用 → lifespan 自动升级纠正
    with TestClient(app) as c2:
        d = c2.get(f"/api/orders/{oid}").json()
        p = item_of(d, "POWER")
        check("升级后失真 POWER 退回待验并标记冲突、列出稿号",
              p["status"] == "pending" and p["resolve_state"] == "conflict"
              and p["conflict_draft_nos"] == ["D-POWER-G01", "LEGACY-PLAIN-01"]
              and p["can_report"] is False, str(p))
        check("升级后历史报验指针保留",
              p["reported_draft_no"] == "D-POWER-G01", str(p))
        light = item_of(d, "LIGHT")
        check("升级后未受影响的 LIGHT 进度仍 reported",
              light["status"] == "reported"
              and light["reported_draft_no"] == "D-LIGHT-G01", str(light))
        recs_after = c2.get(f"/api/orders/{oid}/records").json()["records"]
        check("升级后报验记录完整保留（条数与稿号不变）",
              len(recs_after) == len(recs_before)
              and [r["draft_no"] for r in recs_after]
              == [r["draft_no"] for r in recs_before], str(recs_after))
        # 升级幂等：再查一次不应再产生变化（无异常即可，状态保持）
        d2 = c2.get(f"/api/orders/{oid}").json()
        check("升级幂等：再次查询冲突状态稳定",
              item_of(d2, "POWER")["resolve_state"] == "conflict"
              and item_of(d2, "LIGHT")["status"] == "reported", str(d2["summary"]))


def main() -> int:
    print("=" * 72)
    print("巡展保养步骤单 API —— 端到端自测")
    print("=" * 72)
    scenario_smoke()
    scenario_overlap()
    scenario_swap_and_persist()
    scenario_plain_draft_and_consistency()
    scenario_legacy_upgrade()
    print("\n" + "=" * 72)
    print(f"结果：{PASS} 项通过，{FAIL} 项失败")
    if FAILURES:
        print("\n失败明细：")
        for f in FAILURES:
            print(" -", f)
    print("=" * 72)
    return 1 if FAIL else 0


if __name__ == "__main__":
    raise SystemExit(main())
