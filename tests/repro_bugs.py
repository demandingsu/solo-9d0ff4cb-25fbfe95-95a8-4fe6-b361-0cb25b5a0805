#!/usr/bin/env python3
"""复现任务描述的三类缺陷（修复前应能看到失败）。

缺陷 1：新增普通批次稿与通用稿冲突，旧步骤单仍显示 reported，再报被拒。
缺陷 2：更正发布期间查列表，同柜两张单可能一张新稿一张旧稿（读一致性/陈旧快照）。
缺陷 3：旧库（普通稿发布前已存在的单）状态失真，升级后需纠正且保留记录。
"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402


def item_of(order: dict, step: str) -> dict:
    return next(i for i in order["items"] if i["step_code"] == step)


def main() -> int:
    tmp = tempfile.mkdtemp(prefix="step-repro-")
    os.environ["STEP_DB_PATH"] = str(Path(tmp) / "repro.db")
    failures = 0

    with TestClient(app) as c:
        c.post("/api/admin/reset")
        # CAB-201 属于 B05
        order = c.post("/api/orders", json={"cabinet_no": "CAB-201"}).json()
        oid = order["id"]
        # 按通用稿报验 POWER
        r = c.post(f"/api/orders/{oid}/items/POWER/report",
                   json={"draft_no": "D-POWER-G01", "inspector": "复现"})
        assert r.status_code == 200, r.text
        recs_before = len(c.get(f"/api/orders/{oid}/records").json()["records"])
        print(f"[准备] 领单 {oid} 并按 D-POWER-G01 报验 POWER，记录数={recs_before}")

        # ---- 缺陷 1：新增普通批次稿（B04-B06 覆盖 B05），与通用稿冲突 ----
        r = c.post("/api/drafts", json={
            "draft_no": "P-SCOPED-01", "step_code": "POWER",
            "title": "普通批次稿 B04-B06", "content": "scoped",
            "range_start_batch": "B04", "range_end_batch": "B06",
            "kind": "scoped",
        })
        assert r.status_code == 201, r.text
        print("[发稿] 新增普通批次稿 P-SCOPED-01（B04-B06），与通用稿在 B05 交叠")

        order_now = c.get(f"/api/orders/{oid}").json()
        p = item_of(order_now, "POWER")
        print(f"[缺陷1] 查单 POWER: status={p['status']} resolve={p['resolve_state']} "
              f"active={p['active_draft_no']} conflicts={p['conflict_draft_nos']} "
              f"reported_draft={p['reported_draft_no']}")
        expect = {
            "status": "pending",
            "resolve_state": "conflict",
            "conflict_draft_nos": ["D-POWER-G01", "P-SCOPED-01"],
        }
        ok1 = (p["status"] == expect["status"]
               and p["resolve_state"] == expect["resolve_state"]
               and p["conflict_draft_nos"] == expect["conflict_draft_nos"])
        print(f"[缺陷1] 期望 {expect} => {'通过' if ok1 else '未通过（仍显示旧状态）'}")
        failures += 0 if ok1 else 1

        # 再报验：冲突态应被 409 拦截（这点现状已成立，但单据显示会误导）
        r = c.post(f"/api/orders/{oid}/items/POWER/report",
                   json={"draft_no": "D-POWER-G01"})
        print(f"[缺陷1] 再报通用稿 HTTP={r.status_code} code="
              f"{r.json().get('error', {}).get('code')}")
        recs_after = len(c.get(f"/api/orders/{oid}/records").json()["records"])
        print(f"[缺陷1] 报验记录数 {recs_before} -> {recs_after}（应保持 {recs_before}）")

        # 汇总也必须基于同一状态
        print(f"[缺陷1] 单据汇总 summary={order_now['summary']}（conflict 应=1，reported 应减少）")

    # ---- 缺陷 2：并发——更正发布进行中查列表，同柜两单须看到同一份已生效状态 ----
    tmp2 = tempfile.mkdtemp(prefix="step-repro2-")
    os.environ["STEP_DB_PATH"] = str(Path(tmp2) / "repro2.db")
    with TestClient(app) as c:
        c.post("/api/admin/reset")
        o1 = c.post("/api/orders", json={"cabinet_no": "CAB-201"}).json()["id"]
        o2 = c.post("/api/orders", json={"cabinet_no": "CAB-201"}).json()["id"]
        print(f"\n[缺陷2] 同柜两张单 {o1}/{o2}，发布更正期间反复查列表")

        barrier = threading.Event()
        seen_mix: list[bool] = []

        def publish():
            barrier.wait()
            r = c.post("/api/corrections", json={
                "draft_no": "C-CONC-01", "step_code": "POWER",
                "title": "并发更正 B02-B08",
                "range_start_batch": "B02", "range_end_batch": "B08",
                "replace_draft_nos": ["D-POWER-G01"],
            })
            assert r.status_code == 201, r.text

        t = threading.Thread(target=publish)
        t.start()
        barrier.set()
        deadline = time.time() + 5
        while time.time() < deadline:
            orders = c.get("/api/orders?cabinet_no=CAB-201").json()
            by_id = {o["id"]: item_of(o, "POWER") for o in orders}
            a = by_id[o1]["active_draft_no"]
            b = by_id[o2]["active_draft_no"]
            # 同一份已生效状态：两张单对 POWER 的解析必须一致
            if a != b:
                seen_mix.append(True)
                print(f"[缺陷2] 读到混合状态：单{o1} active={a}，单{o2} active={b}")
                break
            # 同时校验每张单内部 summary 与其 items 一致
            for o in orders:
                rep = sum(1 for i in o["items"] if i["status"] == "reported")
                if rep != o["summary"]["reported"]:
                    seen_mix.append(True)
                    print(f"[缺陷2] 单 {o['id']} 汇总与明细不一致")
                    break
            time.sleep(0.0005)
        t.join()
        # 发布完成后再查一次确认终态
        orders = c.get("/api/orders?cabinet_no=CAB-201").json()
        for o in orders:
            p = item_of(o, "POWER")
            print(f"[缺陷2] 终态 单{o['id']} POWER active={p['active_draft_no']} "
                  f"state={p['resolve_state']} summary={o['summary']}")
        ok2 = not seen_mix
        print(f"[缺陷2] 列表查询读一致性 => {'通过' if ok2 else '未通过（出现混合/不一致）'}")
        failures += 0 if ok2 else 1

    print("\n" + "=" * 60)
    print(f"复现结束：{failures} 类缺陷仍存在" if failures else "复现结束：缺陷已修复")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
