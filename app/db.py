"""SQLite 连接、表结构与演示种子数据。

业务概念：
- batches   出厂批次（code 为批次号，seq 为闭区间比较用的序号）
- steps     保养步骤目录（每步先有一份通用稿）
- cabinets  展柜（按柜号领取步骤单，每柜属于一个出厂批次）
- drafts    步骤稿（通用稿 / 普通批次稿 / 更正稿）
- supersessions 更正稿对旧稿的“批次范围级”替代关系
- orders / order_items  步骤单 / 每步的领单与报验状态
- inspection_records    报验记录（只追加，保留历史）
"""
from __future__ import annotations

import os
import sqlite3
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    code  TEXT PRIMARY KEY,          -- 出厂批次号，如 B03
    seq   INTEGER NOT NULL UNIQUE,   -- 批次序号，范围闭区间比较依据
    label TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS steps (
    code TEXT PRIMARY KEY,           -- 步骤代码，如 POWER
    name TEXT NOT NULL,              -- 步骤名称
    seq  INTEGER NOT NULL             -- 领单时的展示/作业顺序
);

CREATE TABLE IF NOT EXISTS cabinets (
    cabinet_no TEXT PRIMARY KEY,     -- 展柜柜号，如 CAB-201
    batch_code TEXT NOT NULL REFERENCES batches(code),
    name       TEXT NOT NULL DEFAULT '',
    location   TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS drafts (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_no          TEXT NOT NULL UNIQUE,   -- 稿号（业务唯一）
    step_code         TEXT NOT NULL REFERENCES steps(code),
    kind              TEXT NOT NULL DEFAULT 'generic',
                      -- generic=通用稿(全批次) scoped=普通批次稿 correction=更正稿
    title             TEXT NOT NULL,
    content           TEXT NOT NULL DEFAULT '',
    range_start_seq   INTEGER,        -- 适用批次起（含）；NULL 表示不限
    range_end_seq     INTEGER,        -- 适用批次止（含）；NULL 表示不限
    created_by        TEXT NOT NULL DEFAULT '',
    created_at        TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

-- 更正稿在 [range_start_seq, range_end_seq] 范围内替代某一份旧稿。
-- 范围是“范围级”的：同一旧稿可在不同区间被不同更正稿替代。
CREATE TABLE IF NOT EXISTS supersessions (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    old_draft_id      INTEGER NOT NULL REFERENCES drafts(id),
    new_draft_id      INTEGER NOT NULL REFERENCES drafts(id),
    range_start_seq   INTEGER NOT NULL,
    range_end_seq     INTEGER NOT NULL,
    created_at        TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE (old_draft_id, new_draft_id, range_start_seq, range_end_seq)
);

CREATE TABLE IF NOT EXISTS orders (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_no    TEXT NOT NULL UNIQUE,    -- 步骤单号
    cabinet_no  TEXT NOT NULL REFERENCES cabinets(cabinet_no),
    status      TEXT NOT NULL DEFAULT 'open',
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE TABLE IF NOT EXISTS order_items (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id            INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    step_code           TEXT NOT NULL REFERENCES steps(code),
    status              TEXT NOT NULL DEFAULT 'pending',
                        -- pending=待验（含冲突暂停中） reported=已报验
    resolve_state       TEXT NOT NULL DEFAULT 'unique',
                        -- unique=当下唯一可用稿 conflict=多稿冲突 no_draft=无可用稿
    active_draft_no     TEXT,           -- 当前唯一可用稿号（resolve_state=unique 时）
    reported_draft_no   TEXT,           -- 最近一次被接受的报验稿号（历史保留）
    conflict_draft_nos  TEXT NOT NULL DEFAULT '[]', -- 冲突稿号 JSON 数组
    created_at          TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    updated_at          TEXT NOT NULL DEFAULT (datetime('now','localtime')),
    UNIQUE (order_id, step_code)
);

CREATE TABLE IF NOT EXISTS inspection_records (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id    INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
    item_id     INTEGER NOT NULL REFERENCES order_items(id) ON DELETE CASCADE,
    cabinet_no  TEXT NOT NULL,
    step_code   TEXT NOT NULL,
    draft_no    TEXT NOT NULL,           -- 报验时实际使用且被接受的唯一稿号
    result      TEXT NOT NULL DEFAULT 'pass', -- pass / fail
    note        TEXT NOT NULL DEFAULT '',
    inspector   TEXT NOT NULL DEFAULT '',
    created_at  TEXT NOT NULL DEFAULT (datetime('now','localtime'))
);

CREATE INDEX IF NOT EXISTS idx_drafts_step ON drafts(step_code);
CREATE INDEX IF NOT EXISTS idx_super_old ON supersessions(old_draft_id);
CREATE INDEX IF NOT EXISTS idx_super_new ON supersessions(new_draft_id);
CREATE INDEX IF NOT EXISTS idx_items_order ON order_items(order_id);
CREATE INDEX IF NOT EXISTS idx_records_order ON inspection_records(order_id);
"""


def default_db_path() -> Path:
    raw = os.environ.get("STEP_DB_PATH")
    return Path(raw) if raw else PROJECT_ROOT / "data" / "step_sheet.db"


def connect(path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """打开一个带 Row 工厂与外键约束的 SQLite 连接。

    check_same_thread=False：uvicorn 在线程池中处理请求，连接对象可能在
    与创建线程不同的工作线程中使用；每个请求经 get_db() 取得的是独立连接，
    不会有两个线程共享同一连接，因此关闭该限制是安全的。
    """
    db_path = Path(path) if path is not None else default_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


# ---------------------------------------------------------------------------
# 演示种子：10 个批次、4 个保养步骤、3 个展柜、每步 1 份全批次通用稿
# ---------------------------------------------------------------------------

SEED_BATCHES = [
    ("B01", 1, "2026 出厂批次 B01"),
    ("B02", 2, "2026 出厂批次 B02"),
    ("B03", 3, "2026 出厂批次 B03"),
    ("B04", 4, "2026 出厂批次 B04"),
    ("B05", 5, "2026 出厂批次 B05"),
    ("B06", 6, "2026 出厂批次 B06"),
    ("B07", 7, "2026 出厂批次 B07"),
    ("B08", 8, "2026 出厂批次 B08"),
    ("B09", 9, "2026 出厂批次 B09"),
    ("B10", 10, "2026 出厂批次 B10"),
]

SEED_STEPS = [
    ("POWER", "电源与供电检查", 1,
     "检查展柜供电回路、线缆磨损、漏电保护与应急照明；通电测试各支路。"),
    ("LIGHT", "照明与调光检查", 2,
     "检查灯具点亮、色温与调光档位，确认无频闪、无死灯、照度符合展品要求。"),
    ("GLASS", "玻璃与封护保养", 3,
     "清洁展柜玻璃与密封胶条，检查开合锁具、防尘条与玻璃有无裂纹。"),
    ("CLIMATE", "温湿度与密封检查", 4,
     "读取柜内温湿度记录仪，检查调湿装置与密封条，确认温湿度波动在限值内。"),
]

SEED_CABINETS = [
    ("CAB-101", "B03", "展柜 101", "一号展厅 · 东侧"),
    ("CAB-102", "B07", "展柜 102", "一号展厅 · 西侧"),
    ("CAB-201", "B05", "展柜 201", "二号展厅 · 中央"),
]

# 每步先发的通用稿：适用范围 NULL = 全部批次。
SEED_GENERIC_DRAFTS = [
    ("D-POWER-G01", "POWER", "电源与供电检查 · 通用作业稿 V1",
     "1. 断开柜体主电并验电；\n2. 检查电源线、插头与线槽有无破损；\n"
     "3. 测试漏电保护器跳闸与复位；\n4. 逐级通电，测量各支路电压；\n"
     "5. 填写检查结果并由保养员签字报验。"),
    ("D-LIGHT-G01", "LIGHT", "照明与调光检查 · 通用作业稿 V1",
     "1. 逐盏点亮柜内灯具并记录死灯；\n2. 测试 0/25/50/100% 调光档位；\n"
     "3. 用照度计在展品面测三点照度；\n4. 检查频闪与色温一致性；\n5. 记录数据并报验。"),
    ("D-GLASS-G01", "GLASS", "玻璃与封护保养 · 通用作业稿 V1",
     "1. 使用中性清洁剂与无绒布清洁内外玻璃；\n2. 检查玻璃边角与胶条；\n"
     "3. 测试柜门开合、锁具与限位；\n4. 清理防尘条与排水孔；\n5. 拍照留档并报验。"),
    ("D-CLIMATE-G01", "CLIMATE", "温湿度与密封检查 · 通用作业稿 V1",
     "1. 读取并抄录温湿度记录仪近 24h 曲线；\n2. 检查调湿剂/加湿模块状态；\n"
     "3. 检查柜门密封条贴合与变形；\n4. 核对温湿度上下限告警；\n5. 提交记录并报验。"),
]


def seed_demo(conn: sqlite3.Connection) -> None:
    """幂等写入演示数据（已存在的主键/唯一稿号跳过）。"""
    if conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0:
        conn.executemany(
            "INSERT INTO batches(code, seq, label) VALUES (?, ?, ?)", SEED_BATCHES
        )
    if conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0] == 0:
        conn.executemany(
            "INSERT INTO steps(code, name, seq) VALUES (?, ?, ?)",
            [(c, n, s) for c, n, s, _ in SEED_STEPS],
        )
    if conn.execute("SELECT COUNT(*) FROM cabinets").fetchone()[0] == 0:
        conn.executemany(
            "INSERT INTO cabinets(cabinet_no, batch_code, name, location) "
            "VALUES (?, ?, ?, ?)",
            SEED_CABINETS,
        )
    for draft_no, step_code, title, content in SEED_GENERIC_DRAFTS:
        conn.execute(
            "INSERT OR IGNORE INTO drafts"
            "(draft_no, step_code, kind, title, content, "
            " range_start_seq, range_end_seq, created_by) "
            "VALUES (?, ?, 'generic', ?, ?, NULL, NULL, 'system-seed')",
            (draft_no, step_code, title, content),
        )
    conn.commit()


def reset_demo(conn: sqlite3.Connection) -> dict[str, int]:
    """清空全部业务数据并重新播种（仅用于演示/自测环境）。"""
    for table in (
        "inspection_records",
        "order_items",
        "orders",
        "supersessions",
        "drafts",
        "cabinets",
        "steps",
        "batches",
    ):
        conn.execute(f"DELETE FROM {table}")
    conn.commit()
    seed_demo(conn)
    return {
        "batches": conn.execute("SELECT COUNT(*) FROM batches").fetchone()[0],
        "steps": conn.execute("SELECT COUNT(*) FROM steps").fetchone()[0],
        "cabinets": conn.execute("SELECT COUNT(*) FROM cabinets").fetchone()[0],
        "drafts": conn.execute("SELECT COUNT(*) FROM drafts").fetchone()[0],
    }


def upgrade_existing_orders(conn: sqlite3.Connection) -> int:
    """旧库升级：把历史步骤单条目快照校正到当下已生效稿状态。

    背景：早期版本发布【普通批次稿】不会重算已存在的步骤单，可能留下
    “单据显示已报验/唯一稿，但当下其实已换稿或多稿冲突，再报却被 409 拒”
    的失真条目。启动升级时按与发稿/读时核对完全相同的规则重算一遍：
    - 换稿或出现冲突的步骤退回待验，冲突时回列冲突稿号并暂停报验；
    - 已报验且仍是同一份唯一稿、以及未受影响的步骤，进度原样保留；
    - inspection_records 报验记录与 reported_draft_no 历史指针一律不动。

    幂等：状态本就正确的条目不会被更新；返回实际校正的条目数。
    """
    # 延迟导入避免 db ↔ services 循环依赖。
    from .services import begin_immediate, reevaluate_items

    if conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='order_items'"
    ).fetchone() is None:
        return 0
    if conn.execute("SELECT COUNT(*) FROM order_items").fetchone()[0] == 0:
        return 0

    begin_immediate(conn)
    try:
        changes = reevaluate_items(conn, publish_kind="correction")
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return len(changes)
