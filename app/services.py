"""业务逻辑层：批次范围解析、更正替代、领单、报验与发布后重算。

关键规则（与需求逐条对应）：
1. 每步先有全批次通用稿（seed）。
2. 更正稿带批次闭区间 [rs, re]，并显式点名一份或多份同一步旧稿；
   替代关系按“范围级”记录在 supersessions 中——只在该区间内让旧稿失效。
3. 更正区间必须包含首尾批次，且完整落在每份被替代稿的适用区间内。
4. 领单/报验/发布后重算都走同一个 resolve_effective_drafts()：
   取“本柜批次适用且未被（区间内）替代”的稿；0 份=无稿，>=2 份=冲突。
5. 报验只接受当下唯一可用稿号；普通稿/更正稿发布都在同一事务内重算全部
   步骤单，已报验且稿未变 -> 保留 reported；换稿/冲突 -> 回到 pending
   （冲突同时暂停报验并列冲突稿号）。
6. 任何校验/写入失败都回滚，原稿与原进度不变。
7. 读路径（查单/列表/汇总）在同一事务内按“当下已生效稿”逐条目核对存储快照，
   发现失真就地校正（仅校正受影响条目，报验记录与未受影响进度原样保留），
   保证一次列表查询中的所有步骤与汇总对应同一份已生效状态。
"""
from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime
from typing import Any

from .schemas import CorrectionCreate, DraftCreate, OrderCreate, ReportCreate

NEG_INF = -10**9
POS_INF = 10**9


class BizError(Exception):
    """业务错误，由 main 统一转成 JSON 响应。"""

    def __init__(self, status_code: int, code: str, message: str, **extra: Any):
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.extra = extra

    def detail(self) -> dict[str, Any]:
        data: dict[str, Any] = {"code": self.code, "message": self.message}
        data.update(self.extra)
        return data


def begin_immediate(conn: sqlite3.Connection) -> None:
    """显式开启写事务并立刻拿写锁，避免并发发布之间互相错读半生效状态。

    Python sqlite3 默认在首次 DML 时隐式 BEGIN；这里统一改为 BEGIN IMMEDIATE，
    使“写稿 + 重算”全程持锁、原子提交，读连接在提交前后都只能看到完整状态。
    """
    if not conn.in_transaction:
        conn.execute("BEGIN IMMEDIATE")


# ---------------------------------------------------------------------------
# 基础查询
# ---------------------------------------------------------------------------

def batch_seq(conn: sqlite3.Connection, code: str) -> int:
    row = conn.execute("SELECT seq FROM batches WHERE code = ?", (code,)).fetchone()
    if row is None:
        raise BizError(400, "batch_not_found", f"批次不存在：{code}")
    return int(row["seq"])


def get_cabinet(conn: sqlite3.Connection, cabinet_no: str) -> sqlite3.Row:
    row = conn.execute(
        """
        SELECT c.*, b.seq AS batch_seq, b.label AS batch_label
        FROM cabinets c JOIN batches b ON b.code = c.batch_code
        WHERE c.cabinet_no = ?
        """,
        (cabinet_no,),
    ).fetchone()
    if row is None:
        raise BizError(404, "cabinet_not_found", f"展柜不存在：{cabinet_no}")
    return row


def require_step(conn: sqlite3.Connection, step_code: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM steps WHERE code = ?", (step_code,)).fetchone()
    if row is None:
        raise BizError(400, "step_not_found", f"步骤不存在：{step_code}")
    return row


def draft_by_no(conn: sqlite3.Connection, draft_no: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM drafts WHERE draft_no = ?", (draft_no,)).fetchone()
    if row is None:
        raise BizError(400, "draft_not_found", f"被替代稿不存在：{draft_no}")
    return row


def batch_code_maps(conn: sqlite3.Connection) -> tuple[dict[str, sqlite3.Row], dict[int, str]]:
    rows = conn.execute("SELECT * FROM batches").fetchall()
    by_code = {r["code"]: r for r in rows}
    code_by_seq = {int(r["seq"]): r["code"] for r in rows}
    return by_code, code_by_seq


def range_codes(row: sqlite3.Row, code_by_seq: dict[int, str]) -> dict[str, Any]:
    rs, re_ = row["range_start_seq"], row["range_end_seq"]
    return {
        "range_start_seq": rs,
        "range_end_seq": re_,
        "range_start_batch": code_by_seq.get(rs) if rs is not None else None,
        "range_end_batch": code_by_seq.get(re_) if re_ is not None else None,
    }


def draft_to_dict(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    _, code_by_seq = batch_code_maps(conn)
    data = dict(row)
    data.update(range_codes(row, code_by_seq))

    replaces = [
        dict(r)
        for r in conn.execute(
            """
            SELECT su.range_start_seq, su.range_end_seq,
                   od.draft_no AS old_draft_no,
                   nd.draft_no AS new_draft_no
            FROM supersessions su
            JOIN drafts od ON od.id = su.old_draft_id
            JOIN drafts nd ON nd.id = su.new_draft_id
            WHERE su.new_draft_id = ?
            ORDER BY su.id
            """,
            (row["id"],),
        ).fetchall()
    ]
    for link in replaces:
        link["range_start_batch"] = code_by_seq.get(link["range_start_seq"])
        link["range_end_batch"] = code_by_seq.get(link["range_end_seq"])

    superseded = [
        dict(r)
        for r in conn.execute(
            """
            SELECT su.range_start_seq, su.range_end_seq,
                   od.draft_no AS old_draft_no,
                   nd.draft_no AS new_draft_no
            FROM supersessions su
            JOIN drafts od ON od.id = su.old_draft_id
            JOIN drafts nd ON nd.id = su.new_draft_id
            WHERE su.old_draft_id = ?
            ORDER BY su.id
            """,
            (row["id"],),
        ).fetchall()
    ]
    for link in superseded:
        link["range_start_batch"] = code_by_seq.get(link["range_start_seq"])
        link["range_end_batch"] = code_by_seq.get(link["range_end_seq"])

    data["replaces"] = replaces
    data["superseded_scopes"] = superseded
    return data


# ---------------------------------------------------------------------------
# 核心解析：某步骤在某批次下“适用且未被区间替代”的稿
# ---------------------------------------------------------------------------

def resolve_effective_drafts(
    conn: sqlite3.Connection, step_code: str, batch_seq: int
) -> list[sqlite3.Row]:
    """返回该柜批次下当前仍然有效的步骤稿（按稿号排序）。

    两层条件：
    - 稿自身适用区间包含批次序号（NULL 端视为无限）；
    - 不存在一条覆盖该批次的 supersession 把它点名替代掉。
      替代是范围级的：更正区间之外，旧稿仍然有效。
    """
    return conn.execute(
        """
        SELECT d.*
        FROM drafts d
        WHERE d.step_code = ?
          AND COALESCE(d.range_start_seq, ?) <= ?
          AND COALESCE(d.range_end_seq, ?) >= ?
          AND NOT EXISTS (
                SELECT 1 FROM supersessions su
                WHERE su.old_draft_id = d.id
                  AND su.range_start_seq <= ?
                  AND su.range_end_seq >= ?
          )
        ORDER BY d.draft_no ASC
        """,
        (
            step_code,
            NEG_INF, batch_seq,
            POS_INF, batch_seq,
            batch_seq, batch_seq,
        ),
    ).fetchall()


def resolution_public(rows: list[sqlite3.Row]) -> dict[str, Any]:
    nos = [r["draft_no"] for r in rows]
    if len(rows) == 1:
        return {"state": "unique", "draft_no": nos[0], "draft_nos": nos}
    if len(rows) == 0:
        return {"state": "no_draft", "draft_no": None, "draft_nos": []}
    return {"state": "conflict", "draft_no": None, "draft_nos": nos}


def step_resolution_for_cabinet(
    conn: sqlite3.Connection, cabinet: sqlite3.Row, step_code: str
) -> dict[str, Any]:
    rows = resolve_effective_drafts(conn, step_code, int(cabinet["batch_seq"]))
    return resolution_public(rows)


# ---------------------------------------------------------------------------
# 序列化
# ---------------------------------------------------------------------------

def item_to_dict(row: sqlite3.Row, step_name: str | None = None) -> dict[str, Any]:
    try:
        conflicts = json.loads(row["conflict_draft_nos"] or "[]")
    except json.JSONDecodeError:
        conflicts = []
    return {
        "step_code": row["step_code"],
        "step_name": step_name,
        "status": row["status"],                 # pending=待验 reported=已报验
        "resolve_state": row["resolve_state"],   # unique / conflict / no_draft
        "can_report": row["resolve_state"] == "unique",
        "active_draft_no": row["active_draft_no"],
        "reported_draft_no": row["reported_draft_no"],
        "conflict_draft_nos": conflicts,
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def order_to_dict(conn: sqlite3.Connection, order_id: int) -> dict[str, Any]:
    # 读前核对：把该单条目快照校正到当下已生效稿，再在同一连接上读出，
    # 保证 items 与 summary 基于同一份已生效状态（不会新旧稿混显）。
    reconcile_order_items(conn, order_id)
    return _order_dict_without_reconcile(conn, order_id)


def _order_dict_without_reconcile(
    conn: sqlite3.Connection, order_id: int
) -> dict[str, Any]:
    order = conn.execute(
        """
        SELECT o.*, c.name AS cabinet_name, c.location AS cabinet_location,
               c.batch_code, b.seq AS batch_seq, b.label AS batch_label
        FROM orders o
        JOIN cabinets c ON c.cabinet_no = o.cabinet_no
        JOIN batches b ON b.code = c.batch_code
        WHERE o.id = ?
        """,
        (order_id,),
    ).fetchone()
    if order is None:
        raise BizError(404, "order_not_found", f"步骤单不存在：id={order_id}")

    item_rows = conn.execute(
        """
        SELECT i.*, s.name AS step_name
        FROM order_items i JOIN steps s ON s.code = i.step_code
        WHERE i.order_id = ?
        ORDER BY s.seq ASC, i.id ASC
        """,
        (order_id,),
    ).fetchall()

    data = dict(order)
    data["items"] = [item_to_dict(r, r["step_name"]) for r in item_rows]
    data["summary"] = summarize_items(data["items"])
    return data


def summarize_items(items: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(items),
        "reported": sum(1 for i in items if i["status"] == "reported"),
        "pending": sum(1 for i in items if i["status"] == "pending"),
        "conflict": sum(1 for i in items if i["resolve_state"] == "conflict"),
        "no_draft": sum(1 for i in items if i["resolve_state"] == "no_draft"),
    }


def record_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return dict(row)


# ---------------------------------------------------------------------------
# 领单
# ---------------------------------------------------------------------------

def create_order(conn: sqlite3.Connection, payload: OrderCreate) -> dict[str, Any]:
    cabinet = get_cabinet(conn, payload.cabinet_no)
    seq = int(cabinet["batch_seq"])

    order_no = (
        "WO-"
        + datetime.now().strftime("%Y%m%d%H%M%S")
        + "-"
        + secrets.token_hex(2).upper()
    )
    cur = conn.execute(
        "INSERT INTO orders(order_no, cabinet_no, note) VALUES (?, ?, ?)",
        (order_no, payload.cabinet_no, payload.note or ""),
    )
    order_id = int(cur.lastrowid)

    steps = conn.execute("SELECT code FROM steps ORDER BY seq ASC").fetchall()
    for step in steps:
        code = step["code"]
        res = resolution_public(resolve_effective_drafts(conn, code, seq))
        if res["state"] == "unique":
            conn.execute(
                """
                INSERT INTO order_items
                    (order_id, step_code, status, resolve_state,
                     active_draft_no, conflict_draft_nos)
                VALUES (?, ?, 'pending', 'unique', ?, '[]')
                """,
                (order_id, code, res["draft_no"]),
            )
        elif res["state"] == "conflict":
            conn.execute(
                """
                INSERT INTO order_items
                    (order_id, step_code, status, resolve_state,
                     active_draft_no, conflict_draft_nos)
                VALUES (?, ?, 'pending', 'conflict', NULL, ?)
                """,
                (order_id, code, json.dumps(res["draft_nos"], ensure_ascii=False)),
            )
        else:
            conn.execute(
                """
                INSERT INTO order_items
                    (order_id, step_code, status, resolve_state,
                     active_draft_no, conflict_draft_nos)
                VALUES (?, ?, 'pending', 'no_draft', NULL, '[]')
                """,
                (order_id, code),
            )

    conn.commit()
    return order_to_dict(conn, order_id)


def list_orders(conn: sqlite3.Connection, cabinet_no: str | None = None) -> list[dict[str, Any]]:
    # 整个列表查询在同一事务内完成“全量核对 + 逐单读取”：
    # 一次查询中的所有步骤与汇总都对应同一份已生效状态，
    # 不会出现同柜两张单一张新稿、一张旧稿的混合视图。
    begin_immediate(conn)
    try:
        reevaluate_items(conn, publish_kind="correction")
        if cabinet_no:
            rows = conn.execute(
                "SELECT id FROM orders WHERE cabinet_no = ? ORDER BY id DESC",
                (cabinet_no,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT id FROM orders ORDER BY id DESC").fetchall()
        result = [_order_dict_without_reconcile(conn, r["id"]) for r in rows]
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return result


# ---------------------------------------------------------------------------
# 报验
# ---------------------------------------------------------------------------

def submit_report(
    conn: sqlite3.Connection, order_id: int, step_code: str, payload: ReportCreate
) -> dict[str, Any]:
    order = conn.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        raise BizError(404, "order_not_found", f"步骤单不存在：id={order_id}")

    item = conn.execute(
        "SELECT * FROM order_items WHERE order_id = ? AND step_code = ?",
        (order_id, step_code),
    ).fetchone()
    if item is None:
        raise BizError(404, "step_not_in_order", f"步骤单 {order_id} 中没有步骤：{step_code}")

    cabinet = get_cabinet(conn, order["cabinet_no"])
    res = resolution_public(
        resolve_effective_drafts(conn, step_code, int(cabinet["batch_seq"]))
    )

    # 冲突 / 无稿：暂停该步报验，并回列当下稿号集合。
    if res["state"] != "unique":
        raise BizError(
            409,
            "step_not_reportable",
            "该柜该步当下没有唯一可用稿，已暂停报验；请按冲突稿号等待更正或处理交叠",
            order_id=order_id,
            step_code=step_code,
            cabinet_no=order["cabinet_no"],
            resolution=res,
        )

    expected = res["draft_no"]
    if payload.draft_no != expected:
        raise BizError(
            409,
            "draft_mismatch",
            f"报验稿号 {payload.draft_no!r} 不是该柜该步当下唯一可用稿 {expected!r}；"
            "报验只收当下唯一可用的稿号",
            order_id=order_id,
            step_code=step_code,
            cabinet_no=order["cabinet_no"],
            expected_draft_no=expected,
            submitted_draft_no=payload.draft_no,
        )

    cur = conn.execute(
        """
        INSERT INTO inspection_records
            (order_id, item_id, cabinet_no, step_code, draft_no,
             result, note, inspector)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            order_id,
            item["id"],
            order["cabinet_no"],
            step_code,
            expected,
            payload.result,
            payload.note,
            payload.inspector,
        ),
    )
    record_id = int(cur.lastrowid)

    conn.execute(
        """
        UPDATE order_items
           SET status = 'reported',
               resolve_state = 'unique',
               active_draft_no = ?,
               reported_draft_no = ?,
               conflict_draft_nos = '[]',
               updated_at = datetime('now','localtime')
         WHERE id = ?
        """,
        (expected, expected, item["id"]),
    )
    conn.commit()

    record = conn.execute(
        "SELECT * FROM inspection_records WHERE id = ?", (record_id,)
    ).fetchone()
    updated_item = conn.execute(
        "SELECT * FROM order_items WHERE id = ?", (item["id"],)
    ).fetchone()
    step = require_step(conn, step_code)
    return {
        "record": record_to_dict(record),
        "item": item_to_dict(updated_item, step["name"]),
    }


def list_records(conn: sqlite3.Connection, order_id: int) -> list[dict[str, Any]]:
    order = conn.execute("SELECT id FROM orders WHERE id = ?", (order_id,)).fetchone()
    if order is None:
        raise BizError(404, "order_not_found", f"步骤单不存在：id={order_id}")
    rows = conn.execute(
        "SELECT * FROM inspection_records WHERE order_id = ? ORDER BY id ASC",
        (order_id,),
    ).fetchall()
    return [record_to_dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 普通稿 / 批次与展柜录入
# ---------------------------------------------------------------------------

def create_batch(conn: sqlite3.Connection, payload) -> dict[str, Any]:
    if conn.execute("SELECT 1 FROM batches WHERE code = ?", (payload.code,)).fetchone():
        raise BizError(409, "batch_exists", f"批次已存在：{payload.code}")
    if conn.execute("SELECT 1 FROM batches WHERE seq = ?", (payload.seq,)).fetchone():
        raise BizError(409, "batch_seq_exists", f"批次序号已被占用：{payload.seq}")
    conn.execute(
        "INSERT INTO batches(code, seq, label) VALUES (?, ?, ?)",
        (payload.code, payload.seq, payload.label),
    )
    conn.commit()
    return dict(conn.execute("SELECT * FROM batches WHERE code = ?", (payload.code,)).fetchone())


def create_cabinet(conn: sqlite3.Connection, payload) -> dict[str, Any]:
    batch_seq(conn, payload.batch_code)  # 校验批次存在
    if conn.execute(
        "SELECT 1 FROM cabinets WHERE cabinet_no = ?", (payload.cabinet_no,)
    ).fetchone():
        raise BizError(409, "cabinet_exists", f"展柜已存在：{payload.cabinet_no}")
    conn.execute(
        "INSERT INTO cabinets(cabinet_no, batch_code, name, location) VALUES (?, ?, ?, ?)",
        (payload.cabinet_no, payload.batch_code, payload.name, payload.location),
    )
    conn.commit()
    return dict(get_cabinet(conn, payload.cabinet_no))


def create_plain_draft(conn: sqlite3.Connection, payload: DraftCreate) -> dict[str, Any]:
    # ---- 1) 校验（只读阶段，失败不产生任何写入） ----
    require_step(conn, payload.step_code)
    if conn.execute("SELECT 1 FROM drafts WHERE draft_no = ?", (payload.draft_no,)).fetchone():
        raise BizError(409, "draft_no_exists", f"稿号已存在：{payload.draft_no}")

    rs = re_ = None
    if payload.range_start_batch is not None or payload.range_end_batch is not None:
        if payload.range_start_batch is None or payload.range_end_batch is None:
            raise BizError(
                400, "invalid_range", "批次范围必须同时给出起始批次与结束批次，或都留空表示全批次"
            )
        rs = batch_seq(conn, payload.range_start_batch)
        re_ = batch_seq(conn, payload.range_end_batch)
        if rs > re_:
            raise BizError(400, "invalid_range", "起始批次序号大于结束批次序号")

    # ---- 2) 事务写入：普通稿 + 全量步骤单重算同一事务提交 ----
    # 普通批次稿可能与通用稿/既有稿在某些批次交叠成多稿，或直接成为新的唯一稿；
    # 因此与更正稿一样，发稿即按同一套规则重算：换稿/冲突的步骤退回待验，
    # 冲突列出稿号并暂停报验，未受影响进度与报验记录保留。任一失败整体回滚。
    try:
        begin_immediate(conn)
        cur = conn.execute(
            """
            INSERT INTO drafts
                (draft_no, step_code, kind, title, content,
                 range_start_seq, range_end_seq, created_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                payload.draft_no, payload.step_code, payload.kind, payload.title,
                payload.content, rs, re_, payload.created_by,
            ),
        )
        new_id = int(cur.lastrowid)
        changes = reevaluate_items(conn, publish_kind="draft")
        conn.commit()
    except Exception as exc:
        conn.rollback()
        if isinstance(exc, BizError):
            raise
        raise BizError(500, "draft_publish_failed", f"普通稿发布失败，已回滚：{exc}") from exc

    return draft_to_dict(
        conn,
        conn.execute("SELECT * FROM drafts WHERE id = ?", (new_id,)).fetchone(),
    ) | {"changes": changes, "changes_count": len(changes)}


def list_drafts(conn: sqlite3.Connection, step_code: str | None = None) -> list[dict[str, Any]]:
    if step_code:
        require_step(conn, step_code)
        rows = conn.execute(
            "SELECT * FROM drafts WHERE step_code = ? ORDER BY id ASC", (step_code,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM drafts ORDER BY id ASC").fetchall()
    return [draft_to_dict(conn, r) for r in rows]


# ---------------------------------------------------------------------------
# 发布后重算 / 读时一致性核对（共用同一套单条目重算规则）
# ---------------------------------------------------------------------------

def _change_reason(
    old: sqlite3.Row, new_status: str, res: dict[str, Any], *, publish_kind: str = "correction"
) -> str:
    noun = "发稿" if publish_kind == "draft" else "更正"
    if old["status"] == "reported" and new_status == "pending":
        if res["state"] == "unique":
            return f"{noun}换稿：已报验步骤转回待验，需按新稿重新报验"
        if res["state"] == "conflict":
            return f"{noun}后出现多稿冲突：已报验步骤转回待验并暂停报验，等待冲突处理"
        return f"{noun}后无可用稿：已报验步骤转回待验并暂停报验"
    if res["state"] == "conflict":
        return f"{noun}后该步出现多份可用稿，列出冲突稿号并暂停报验"
    if res["state"] == "no_draft":
        return f"{noun}后该步无适用稿，暂停报验"
    if old["resolve_state"] != "unique" and res["state"] == "unique":
        return "冲突/无稿状态解除，恢复唯一可用稿，可继续报验"
    return "可用稿更新"


def _desired_item_state(res: dict[str, Any], current: sqlite3.Row) -> dict[str, Any]:
    """按当下解析结果与该条目当前进度，计算“应有”的存储状态。

    统一规则（普通稿、更正稿、读时核对、旧库升级都走这里）：
    - unique 且已报验稿仍是这份唯一稿 -> 保留 reported；
    - unique 但换稿（或从未报验）-> pending，指向新稿；
    - conflict / no_draft -> 一律 pending，冲突时回列全部冲突稿号并暂停报验；
    - 任何情况下都不改动 reported_draft_no（报验历史指针）与 inspection_records。
    """
    if res["state"] == "unique":
        new_active = res["draft_no"]
        if current["status"] == "reported" and current["reported_draft_no"] == new_active:
            new_status = "reported"
        else:
            new_status = "pending"
        return {
            "status": new_status,
            "resolve_state": "unique",
            "active_draft_no": new_active,
            "conflict_draft_nos": "[]",
        }
    if res["state"] == "conflict":
        return {
            "status": "pending",
            "resolve_state": "conflict",
            "active_draft_no": None,
            "conflict_draft_nos": json.dumps(res["draft_nos"], ensure_ascii=False),
        }
    return {
        "status": "pending",
        "resolve_state": "no_draft",
        "active_draft_no": None,
        "conflict_draft_nos": "[]",
    }


def _item_drifted(current: sqlite3.Row, desired: dict[str, Any]) -> bool:
    return (
        current["status"] != desired["status"]
        or current["resolve_state"] != desired["resolve_state"]
        or (current["active_draft_no"] or None) != (desired["active_draft_no"] or None)
        or (current["conflict_draft_nos"] or "[]") != desired["conflict_draft_nos"]
    )


def _load_item_rows(conn: sqlite3.Connection, order_id: int | None = None):
    """取全部（或指定单的）步骤条目，并带上柜批次序号与步骤名，供重算/核对。"""
    sql = """
        SELECT i.*, o.order_no, o.cabinet_no,
               b.seq AS batch_seq, b.code AS batch_code,
               s.name AS step_name
        FROM order_items i
        JOIN orders o   ON o.id = i.order_id
        JOIN cabinets c ON c.cabinet_no = o.cabinet_no
        JOIN batches b  ON b.code = c.batch_code
        JOIN steps s    ON s.code = i.step_code
    """
    params: tuple[Any, ...] = ()
    if order_id is not None:
        sql += " WHERE i.order_id = ?"
        params = (order_id,)
    sql += " ORDER BY o.id ASC, s.seq ASC"
    return conn.execute(sql, params).fetchall()


def reevaluate_items(
    conn: sqlite3.Connection,
    *,
    order_id: int | None = None,
    publish_kind: str = "correction",
) -> list[dict[str, Any]]:
    """按当下已生效稿重算条目并落库；返回发生变化的明细列表（无变化为空列表）。

    order_id=None 时重算全部步骤单（发稿/更正/旧库升级用）；
    给定 order_id 时只重算该单（读时核对用）。重算只改 order_items 快照，
    绝不触碰 inspection_records 与 reported_draft_no 历史指针。
    """
    rows = _load_item_rows(conn, order_id)
    changes: list[dict[str, Any]] = []
    for r in rows:
        res = resolution_public(
            resolve_effective_drafts(conn, r["step_code"], int(r["batch_seq"]))
        )
        desired = _desired_item_state(res, r)
        if not _item_drifted(r, desired):
            continue

        conn.execute(
            """
            UPDATE order_items
               SET status = ?,
                   resolve_state = ?,
                   active_draft_no = ?,
                   conflict_draft_nos = ?,
                   updated_at = datetime('now','localtime')
             WHERE id = ?
            """,
            (
                desired["status"],
                desired["resolve_state"],
                desired["active_draft_no"],
                desired["conflict_draft_nos"],
                r["id"],
            ),
        )
        changes.append(
            {
                "order_id": r["order_id"],
                "order_no": r["order_no"],
                "cabinet_no": r["cabinet_no"],
                "batch_code": r["batch_code"],
                "step_code": r["step_code"],
                "step_name": r["step_name"],
                "item_id": r["id"],
                "from_status": r["status"],
                "to_status": desired["status"],
                "from_resolve_state": r["resolve_state"],
                "to_resolve_state": desired["resolve_state"],
                "active_draft_no": desired["active_draft_no"],
                "conflict_draft_nos": json.loads(desired["conflict_draft_nos"]),
                "can_report": desired["resolve_state"] == "unique",
                "reason": _change_reason(r, desired["status"], res,
                                         publish_kind=publish_kind),
            }
        )
    return changes


def reconcile_order_items(conn: sqlite3.Connection, order_id: int) -> int:
    """读时一致性核对：把该单条目快照校正到当下已生效状态，返回校正条数。

    在一个事务内完成“核对 + 校正 + 提交”，因此随后读出的 items 与 summary
    必然对应同一份已生效状态；未失真的条目不动，报验记录与未受影响进度保留。
    """
    begin_immediate(conn)
    try:
        changes = reevaluate_items(conn, order_id=order_id, publish_kind="correction")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return len(changes)


def publish_correction(conn: sqlite3.Connection, payload: CorrectionCreate) -> dict[str, Any]:
    """发布更正稿。

    所有语义校验先于任何写操作；写入与全量重算在同一事务内，
    任一环节失败即 ROLLBACK —— 原步骤单与进度原样保留。
    """
    # ---- 1) 校验（只读阶段，失败不会产生任何写入） ----
    require_step(conn, payload.step_code)

    if conn.execute(
        "SELECT 1 FROM drafts WHERE draft_no = ?", (payload.draft_no,)
    ).fetchone():
        raise BizError(
            409, "draft_no_exists", f"稿号已存在，更正发布失败：{payload.draft_no}"
        )

    rs = batch_seq(conn, payload.range_start_batch)
    re_ = batch_seq(conn, payload.range_end_batch)
    if rs > re_:
        raise BizError(
            400,
            "invalid_range",
            f"批次范围非法：{payload.range_start_batch} 晚于 {payload.range_end_batch}；"
            "范围须含首尾批次且起始不晚于结束",
            range={"start": payload.range_start_batch, "end": payload.range_end_batch},
        )

    old_rows: list[sqlite3.Row] = []
    seen: set[str] = set()
    for old_no in payload.replace_draft_nos:
        if old_no in seen:
            continue
        seen.add(old_no)
        old = draft_by_no(conn, old_no)

        if old["step_code"] != payload.step_code:
            old_step = require_step(conn, old["step_code"])
            raise BizError(
                400,
                "step_mismatch",
                f"更正只能替代同一步旧稿：点名稿 {old_no} 属于步骤 "
                f"{old['step_code']}（{old_step['name']}），"
                f"而更正稿属于 {payload.step_code}",
                correction_step=payload.step_code,
                replaced_draft={"draft_no": old_no, "step_code": old["step_code"]},
            )

        old_rs = old["range_start_seq"] if old["range_start_seq"] is not None else NEG_INF
        old_re = old["range_end_seq"] if old["range_end_seq"] is not None else POS_INF
        if not (old_rs <= rs and re_ <= old_re):
            _, code_by_seq = batch_code_maps(conn)
            raise BizError(
                400,
                "range_outside_replaced",
                f"更正范围 {payload.range_start_batch}~{payload.range_end_batch} "
                f"（序号 {rs}~{re_}）必须落在被替代稿 {old_no} 的适用范围内 "
                f"[{code_by_seq.get(old['range_start_seq']) or '不限'} ~ "
                f"{code_by_seq.get(old['range_end_seq']) or '不限'}]",
                correction_range={"start_seq": rs, "end_seq": re_},
                replaced_draft={
                    "draft_no": old_no,
                    "range_start_batch": code_by_seq.get(old["range_start_seq"]),
                    "range_end_batch": code_by_seq.get(old["range_end_seq"]),
                },
            )
        old_rows.append(old)

    # ---- 2) 事务写入：更正稿 + 范围级替代关系 + 全量重算 ----
    try:
        begin_immediate(conn)
        cur = conn.execute(
            """
            INSERT INTO drafts
                (draft_no, step_code, kind, title, content,
                 range_start_seq, range_end_seq, created_by)
            VALUES (?, ?, 'correction', ?, ?, ?, ?, ?)
            """,
            (
                payload.draft_no, payload.step_code, payload.title, payload.content,
                rs, re_, payload.created_by,
            ),
        )
        new_id = int(cur.lastrowid)

        replaced: list[dict[str, Any]] = []
        for old in old_rows:
            conn.execute(
                """
                INSERT INTO supersessions
                    (old_draft_id, new_draft_id, range_start_seq, range_end_seq)
                VALUES (?, ?, ?, ?)
                """,
                (old["id"], new_id, rs, re_),
            )
            replaced.append(
                {
                    "old_draft_no": old["draft_no"],
                    "old_step_code": old["step_code"],
                    "range_start_batch": payload.range_start_batch,
                    "range_end_batch": payload.range_end_batch,
                    "range_start_seq": rs,
                    "range_end_seq": re_,
                }
            )

        changes = reevaluate_items(conn, publish_kind="correction")
        conn.commit()
    except Exception as exc:  # 任何失败都整体回滚，沿用原单与进度
        conn.rollback()
        if isinstance(exc, BizError):
            raise
        raise BizError(500, "publish_failed", f"更正发布失败，已回滚：{exc}") from exc

    new_draft = conn.execute("SELECT * FROM drafts WHERE id = ?", (new_id,)).fetchone()
    return {
        "draft": draft_to_dict(conn, new_draft),
        "replaced": replaced,
        "changes": changes,
        "changes_count": len(changes),
    }


# ---------------------------------------------------------------------------
# 预览：某柜各步骤当下解析结果（不建单）
# ---------------------------------------------------------------------------

def cabinet_resolution(conn: sqlite3.Connection, cabinet_no: str) -> dict[str, Any]:
    cabinet = get_cabinet(conn, cabinet_no)
    steps = conn.execute("SELECT * FROM steps ORDER BY seq ASC").fetchall()
    result_items = []
    for s in steps:
        res = step_resolution_for_cabinet(conn, cabinet, s["code"])
        result_items.append(
            {
                "step_code": s["code"],
                "step_name": s["name"],
                **res,
            }
        )
    return {
        "cabinet_no": cabinet["cabinet_no"],
        "batch_code": cabinet["batch_code"],
        "batch_seq": int(cabinet["batch_seq"]),
        "items": result_items,
    }
