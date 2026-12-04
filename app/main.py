"""巡展保养步骤单 API（FastAPI + SQLite）。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
交互文档：
    http://127.0.0.1:8000/docs
"""
from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from . import services
from .db import connect, init_db, reset_demo, seed_demo, upgrade_existing_orders
from .schemas import (
    BatchCreate,
    CabinetCreate,
    CorrectionCreate,
    DraftCreate,
    OrderCreate,
    ReportCreate,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"

API_TITLE = "巡展保养员步骤单 API"
API_DESC = """
## 业务规则

巡展保养员**按柜号领取步骤单**，系统用 SQLite 保存展柜出厂批次、步骤稿与报验记录。

1. **每步先发通用稿**（适用全部批次）。
2. **更正稿**只在指定的批次闭区间（含首尾批次）内，替代其**点名的一份或多份同一步旧稿**。
3. 更正区间必须**完整落在每份被替代稿的适用范围之内**，否则发布失败、整体回滚。
4. **领单**时每步取「本柜批次适用且未被区间替代」的稿：
   - 恰有 1 份 → 待验，记录稿号；
   - 多于 1 份 → 返回 `conflict` 并列出全部冲突稿号，**暂停该步报验**；
   - 0 份 → `no_draft`，同样暂停。
5. **报验**只接收该柜该步**当下唯一可用**的稿号，否则 409。
6. **普通稿与更正稿一视同仁**：发稿即在同一事务内重算所有步骤单，
   普通稿与受影响步骤的状态一起生效；发稿失败则原稿、原进度照旧（整体回滚）。
   - 已报验且当下仍是同一份唯一稿 → **保留进度**；
   - 已报验但换了稿 / 出现冲突 / 无稿 → **转回待验**（冲突时列出稿号并暂停报验）；
   - 其余步骤进度不变，报验记录只追加、不删除。
7. **查单/列表先做一致性核对**：一次查询中的所有步骤与汇总都对应同一份已生效状态，
   不会出现同柜两张单一张新稿、一张旧稿；服务重启时也会纠正旧库里的失真条目。
8. 发稿（校验或写入）失败 → 事务回滚，**沿用原单与进度**。

可直接在 `/docs` 点 “Try it out” 按 `POST /api/admin/reset` → `POST /api/orders`
→ `POST /api/orders/{id}/items/{step}/report` → `POST /api/corrections` 的顺序演练。
"""


@asynccontextmanager
async def lifespan(app: FastAPI):
    conn = connect()
    try:
        init_db(conn)
        seed_demo(conn)
        # 旧库升级：纠正普通稿/更正发布后遗留的失真步骤单条目（幂等，
        # 保留报验记录与未受影响进度）。新库无条目时返回 0，不产生写入。
        upgraded = upgrade_existing_orders(conn)
        if upgraded:
            print(f"[startup] 已校正 {upgraded} 个与当下已生效稿不一致的历史步骤条目")
    finally:
        conn.close()
    yield


app = FastAPI(
    title=API_TITLE,
    description=API_DESC,
    version="1.0.0",
    lifespan=lifespan,
    # 关闭默认 CDN 版 /docs，改用随镜像打包的本地 Swagger UI 资源（离线可演示）
    docs_url=None,
    openapi_tags=[
        {"name": "0-演示与健康", "description": "健康检查、演示重置与首页"},
        {"name": "1-基础数据", "description": "出厂批次、步骤目录、展柜"},
        {"name": "2-步骤稿与更正", "description": "通用稿/批次稿查询、更正发布与替代规则"},
        {"name": "3-步骤单与报验", "description": "按柜号领单、冲突列出、报验、记录"},
    ],
)


def get_db():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@app.exception_handler(services.BizError)
async def biz_error_handler(_request, exc: services.BizError):
    return JSONResponse(status_code=exc.status_code, content={"error": exc.detail()})


@app.exception_handler(sqlite3.Error)
async def sqlite_error_handler(_request, exc: sqlite3.Error):
    return JSONResponse(
        status_code=500,
        content={"error": {"code": "sqlite_error", "message": f"数据库错误：{exc}"}},
    )


# 本地 Swagger UI 静态资源（app/static/swagger，随 Docker 镜像打包）
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/docs", include_in_schema=False)
async def custom_swagger_docs():
    """使用本地 swagger-ui-dist 资源渲染 /docs，不依赖外网 CDN。"""
    return get_swagger_ui_html(
        openapi_url=app.openapi_url or "/openapi.json",
        title=f"{app.title} - Swagger UI",
        swagger_js_url="/static/swagger/swagger-ui-bundle.js",
        swagger_css_url="/static/swagger/swagger-ui.css",
    )


# ---------------------------------------------------------------------------
# 首页 / 健康
# ---------------------------------------------------------------------------

ROOT_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>巡展保养步骤单 API</title>
<style>
  body{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;
       max-width:920px;margin:0 auto;padding:40px 24px;color:#1f2937;line-height:1.7}
  h1{font-size:28px;margin-bottom:4px}
  .sub{color:#6b7280;margin-top:0}
  .cards{display:flex;gap:16px;flex-wrap:wrap;margin:28px 0}
  a.card{display:block;flex:1 1 240px;border:1px solid #e5e7eb;border-radius:12px;
         padding:18px 20px;text-decoration:none;color:#111827;transition:.15s;background:#fafafa}
  a.card:hover{border-color:#2563eb;box-shadow:0 4px 14px rgba(37,99,235,.12);transform:translateY(-2px)}
  a.card b{color:#2563eb;font-size:18px}
  code{background:#f3f4f6;padding:2px 6px;border-radius:4px;font-size:13px}
  ol li{margin:6px 0}
  .tag{display:inline-block;background:#eff6ff;color:#1d4ed8;border-radius:999px;
       padding:1px 10px;font-size:12px;margin-right:6px}
</style></head><body>
<h1>巡展保养员步骤单 API</h1>
<p class="sub">FastAPI + SQLite · 批次范围级更正替代 · 交叠冲突拦截 · 发布事务原子性</p>
<div class="cards">
  <a class="card" href="/docs"><b>📘 /docs 交互式文档</b><br>Swagger UI，可直接 Try it out 演练全部接口</a>
  <a class="card" href="/redoc"><b>📗 /redoc 参考文档</b><br>按资源浏览接口与 Schema</a>
  <a class="card" href="/openapi.json"><b>⚙️ /openapi.json</b><br>OpenAPI 3 描述文件</a>
</div>
<h2>三分钟演示路径</h2>
<ol>
  <li><span class="tag">重置</span><code>POST /api/admin/reset</code> 恢复种子：10 个批次、4 个步骤、3 个展柜、每步 1 份通用稿。</li>
  <li><span class="tag">领单</span><code>POST /api/orders</code> 入参 <code>{"cabinet_no":"CAB-201"}</code>（出厂批次 B05），每步取通用稿。</li>
  <li><span class="tag">报验</span><code>POST /api/orders/{id}/items/POWER/report</code> 提交 <code>{"draft_no":"D-POWER-G01"}</code>。</li>
  <li><span class="tag">更正</span><code>POST /api/corrections</code> 发布 <code>CORR-DEMO-01</code>（B02–B08，点名替代 <code>D-POWER-G01</code>）：已报验的 POWER 自动转回待验。</li>
  <li><span class="tag">交叠</span>再发 <code>CORR-DEMO-02</code>（B05–B10 替代同一通用稿）：B05 处两份更正稿交叠，步骤变 <code>conflict</code> 并暂停报验。</li>
  <li><span class="tag">解冲突</span>发 <code>CORR-DEMO-03</code>（仅 B05，点名替代前两份更正稿）→ 唯一稿恢复，报验成功。</li>
</ol>
<p>命令行全程脚本：<code>scripts/demo.sh</code>；自动化断言：<code>tests/selftest.py</code>。</p>
</body></html>"""


@app.get("/", include_in_schema=False)
def root():
    return HTMLResponse(ROOT_HTML)


@app.get("/api/health", tags=["0-演示与健康"], summary="健康检查")
def health():
    return {"status": "ok", "service": "tour-exhibit-step-api", "docs": "/docs"}


# ---------------------------------------------------------------------------
# 基础数据
# ---------------------------------------------------------------------------

@app.get("/api/batches", tags=["1-基础数据"], summary="列出出厂批次（含序号）")
def list_batches(conn: sqlite3.Connection = Depends(get_db)):
    return [dict(r) for r in conn.execute("SELECT * FROM batches ORDER BY seq").fetchall()]


@app.post("/api/batches", tags=["1-基础数据"], status_code=201, summary="录入出厂批次")
def create_batch(payload: BatchCreate, conn: sqlite3.Connection = Depends(get_db)):
    return services.create_batch(conn, payload)


@app.get("/api/steps", tags=["1-基础数据"], summary="列出保养步骤目录")
def list_steps(conn: sqlite3.Connection = Depends(get_db)):
    return [dict(r) for r in conn.execute("SELECT * FROM steps ORDER BY seq").fetchall()]


@app.get("/api/cabinets", tags=["1-基础数据"], summary="列出展柜（含出厂批次）")
def list_cabinets(conn: sqlite3.Connection = Depends(get_db)):
    rows = conn.execute(
        """
        SELECT c.*, b.seq AS batch_seq, b.label AS batch_label
        FROM cabinets c JOIN batches b ON b.code = c.batch_code
        ORDER BY c.cabinet_no
        """
    ).fetchall()
    return [dict(r) for r in rows]


@app.post("/api/cabinets", tags=["1-基础数据"], status_code=201, summary="录入展柜并指定出厂批次")
def create_cabinet(payload: CabinetCreate, conn: sqlite3.Connection = Depends(get_db)):
    return services.create_cabinet(conn, payload)


@app.get(
    "/api/cabinets/{cabinet_no}/resolution",
    tags=["1-基础数据"],
    summary="预览某柜各步骤当下可用稿（不建单）",
)
def cabinet_resolution(cabinet_no: str, conn: sqlite3.Connection = Depends(get_db)):
    return services.cabinet_resolution(conn, cabinet_no)


# ---------------------------------------------------------------------------
# 步骤稿与更正
# ---------------------------------------------------------------------------

@app.get("/api/drafts", tags=["2-步骤稿与更正"], summary="列步骤稿（含替代/被替代范围）")
def list_drafts(step_code: str | None = None, conn: sqlite3.Connection = Depends(get_db)):
    return services.list_drafts(conn, step_code)


@app.post(
    "/api/drafts",
    tags=["2-步骤稿与更正"],
    status_code=201,
    summary="创建普通步骤稿（通用稿范围留空；批次稿给首尾批次）",
)
def create_draft(payload: DraftCreate, conn: sqlite3.Connection = Depends(get_db)):
    return services.create_plain_draft(conn, payload)


@app.post(
    "/api/corrections",
    tags=["2-步骤稿与更正"],
    status_code=201,
    summary="发布更正稿（点名替代同一步旧稿 + 批次范围校验 + 全量重算）",
    response_description="更正稿、替代关系，以及受影响步骤单条目的变化明细",
)
def publish_correction(payload: CorrectionCreate, conn: sqlite3.Connection = Depends(get_db)):
    return services.publish_correction(conn, payload)


# ---------------------------------------------------------------------------
# 步骤单与报验
# ---------------------------------------------------------------------------

@app.post(
    "/api/orders",
    tags=["3-步骤单与报验"],
    status_code=201,
    summary="按柜号领取步骤单（每步解析当下适用且未被替代的稿）",
)
def create_order(payload: OrderCreate, conn: sqlite3.Connection = Depends(get_db)):
    return services.create_order(conn, payload)


@app.get("/api/orders", tags=["3-步骤单与报验"], summary="列出步骤单（可按柜号过滤）")
def list_orders(cabinet_no: str | None = None, conn: sqlite3.Connection = Depends(get_db)):
    return services.list_orders(conn, cabinet_no)


@app.get("/api/orders/{order_id}", tags=["3-步骤单与报验"], summary="查看步骤单及各步状态")
def get_order(order_id: int, conn: sqlite3.Connection = Depends(get_db)):
    return services.order_to_dict(conn, order_id)


@app.post(
    "/api/orders/{order_id}/items/{step_code}/report",
    tags=["3-步骤单与报验"],
    summary="报验某一步（只收该柜该步当下唯一可用稿号）",
)
def report_step(
    order_id: int,
    step_code: str,
    payload: ReportCreate,
    conn: sqlite3.Connection = Depends(get_db),
):
    return services.submit_report(conn, order_id, step_code, payload)


@app.get(
    "/api/orders/{order_id}/records",
    tags=["3-步骤单与报验"],
    summary="查看步骤单的全部报验记录（只追加历史）",
)
def list_records(order_id: int, conn: sqlite3.Connection = Depends(get_db)):
    return {"order_id": order_id, "records": services.list_records(conn, order_id)}


# ---------------------------------------------------------------------------
# 演示管理
# ---------------------------------------------------------------------------

@app.post(
    "/api/admin/reset",
    tags=["0-演示与健康"],
    summary="清空并重置为演示种子数据（仅演示/自测用）",
)
def admin_reset(conn: sqlite3.Connection = Depends(get_db)):
    counts = reset_demo(conn)
    return {"reset": True, "counts": counts}
