#!/usr/bin/env python3
"""真实 HTTP 并发一致性压测（对运行中的 uvicorn 调用）。

一个写线程串行发布多份更正/普通稿；多个读线程在期间高频 GET /api/orders，
断言每次响应内：
  1) 同柜任意两张单对同一步骤的 resolve_state/active_draft_no/冲突稿号完全一致；
  2) 每张单 summary 与其 items 明细严格吻合。
任一断言失败即打印混合快照并以非零退出。
"""
from __future__ import annotations

import json
import sys
import threading
import time
import urllib.request
import urllib.error

BASE = "http://127.0.0.1:8000"
CAB = "CAB-201"  # B05

violations: list[str] = []
checked = {"lists": 0, "orders": 0}
lock = threading.Lock()


def call(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def item_of(order: dict, step: str) -> dict:
    return next(i for i in order["items"] if i["step_code"] == step)


def consistent(orders: list[dict]) -> str | None:
    # 1) 同柜同步骤跨单的“稿解析维度”必须一致（同一份已生效状态）。
    #    注意 status(reported/pending) 是各单自己的作业进度，允许不同，不纳入比较。
    by_step: dict[str, set] = {}
    for o in orders:
        if o["cabinet_no"] != CAB:
            continue
        for i in o["items"]:
            key = (i["resolve_state"], i["active_draft_no"],
                   tuple(i["conflict_draft_nos"]))
            by_step.setdefault(i["step_code"], set()).add(key)
    for step, states in by_step.items():
        if len(states) > 1:
            return f"步骤 {step} 跨单稿解析状态不一致: {states}"
    # 2) 汇总与明细一致
    for o in orders:
        s = o["summary"]
        calc = {
            "total": len(o["items"]),
            "reported": sum(1 for i in o["items"] if i["status"] == "reported"),
            "pending": sum(1 for i in o["items"] if i["status"] == "pending"),
            "conflict": sum(1 for i in o["items"] if i["resolve_state"] == "conflict"),
            "no_draft": sum(1 for i in o["items"] if i["resolve_state"] == "no_draft"),
        }
        if calc != s:
            return f"单 {o['id']} 汇总 {s} 与明细 {calc} 不符"
    return None


def reader(stop: threading.Event):
    while not stop.is_set():
        try:
            st, orders = call("GET", f"/api/orders?cabinet_no={CAB}")
            if st != 200:
                with lock:
                    violations.append(f"列表 HTTP {st}: {orders}")
                return
            err = consistent(orders)
            with lock:
                checked["lists"] += 1
                checked["orders"] += len(orders)
            if err:
                with lock:
                    violations.append(err)
                return
            # 单查明细也要内部自洽
            for o in orders:
                st2, detail = call("GET", f"/api/orders/{o['id']}")
                if st2 == 200:
                    e2 = consistent([detail])
                    with lock:
                        checked["lists"] += 1
                    if e2:
                        with lock:
                            violations.append(e2)
                        return
        except Exception as exc:  # 网络抖动等
            with lock:
                violations.append(f"读异常: {exc!r}")
            return


def writer(stop: threading.Event):
    pubs = [
        ("correction", {
            "draft_no": "CC-01", "step_code": "POWER", "title": "并发更正1 B02-B08",
            "range_start_batch": "B02", "range_end_batch": "B08",
            "replace_draft_nos": ["D-POWER-G01"]}),
        ("scoped", {
            "draft_no": "PD-01", "step_code": "LIGHT", "title": "普通稿 B04-B06",
            "range_start_batch": "B04", "range_end_batch": "B06", "kind": "scoped"}),
        ("correction", {
            "draft_no": "CC-02", "step_code": "POWER", "title": "并发更正2 B05-B10",
            "range_start_batch": "B05", "range_end_batch": "B10",
            "replace_draft_nos": ["D-POWER-G01"]}),
        ("scoped", {
            "draft_no": "PD-02", "step_code": "GLASS", "title": "普通稿 B05",
            "range_start_batch": "B05", "range_end_batch": "B05", "kind": "scoped"}),
        ("correction", {
            "draft_no": "CC-03", "step_code": "POWER", "title": "解冲突 B05",
            "range_start_batch": "B05", "range_end_batch": "B05",
            "replace_draft_nos": ["CC-01", "CC-02"]}),
    ]
    for kind, body in pubs:
        path = "/api/corrections" if kind == "correction" else "/api/drafts"
        st, resp = call("POST", path, body)
        if st not in (200, 201):
            with lock:
                violations.append(f"写失败 {body['draft_no']} HTTP {st}: {resp}")
            return
        time.sleep(0.05)
    stop.set()


def main() -> int:
    call("POST", "/api/admin/reset", {})
    # 同柜建 4 张单，并把其中两步报验，制造 reported 进度
    ids = []
    for _ in range(4):
        st, o = call("POST", "/api/orders", {"cabinet_no": CAB})
        assert st == 201, (st, o)
        ids.append(o["id"])
    call("POST", f"/api/orders/{ids[0]}/items/POWER/report",
         {"draft_no": "D-POWER-G01", "inspector": "压测"})
    call("POST", f"/api/orders/{ids[1]}/items/LIGHT/report",
         {"draft_no": "D-LIGHT-G01", "inspector": "压测"})

    stop = threading.Event()
    readers = [threading.Thread(target=reader, args=(stop,)) for _ in range(4)]
    for t in readers:
        t.start()
    w = threading.Thread(target=writer, args=(stop,))
    w.start()
    w.join()
    time.sleep(0.5)
    stop.set()
    for t in readers:
        t.join()

    print(f"完成：列表/明细响应核对 {checked['lists']} 次，覆盖单据 {checked['orders']} 单次")
    if violations:
        print("发现一致性违规：")
        for v in violations[:10]:
            print(" -", v)
        return 1
    print("✓ 所有响应内同柜跨单状态一致、汇总与明细吻合，无新旧稿混合视图")

    # 终态核对
    st, orders = call("GET", f"/api/orders?cabinet_no={CAB}")
    for o in orders:
        p = item_of(o, "POWER")
        assert p["active_draft_no"] == "CC-03" and p["resolve_state"] == "unique", p
        g = item_of(o, "GLASS")
        assert g["resolve_state"] == "conflict", g
    print(f"✓ 终态：{len(orders)} 张单 POWER 均为唯一稿 CC-03，GLASS 均为普通稿冲突")
    return 0


if __name__ == "__main__":
    sys.exit(main())
