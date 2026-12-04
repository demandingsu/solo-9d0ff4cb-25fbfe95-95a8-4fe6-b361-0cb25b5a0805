# 巡展保养员步骤单 API

巡展保养员**按柜号领取步骤单**的后端服务：FastAPI + SQLite，管理展柜出厂批次、
步骤稿（通用稿 / 普通批次稿 / 更正稿）与报验记录，实现批次范围级更正替代、
交叠冲突拦截、领单后换稿自动回退、**普通稿发稿联动重算**、**查单/列表读一致性
核对**与发布事务原子性，并在启动时**纠正旧库遗留的失真步骤单**。

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build
# 首次构建后访问：
#   交互式文档  http://localhost:8000/docs   （Swagger UI 资源已随镜像打包，离线可用）
#   演示首页    http://localhost:8000/
#   健康检查    http://localhost:8000/api/health
```

SQLite 数据保存在命名卷 `tour-exhibit-step-data`（容器内 `/data/step_sheet.db`），
`docker compose down` 不删卷；`docker compose down -v` 才清除数据。

容器内运行自测（可选）：

```bash
docker compose run --rm step-api python tests/selftest.py
```

## 本地运行（无 Docker 时）

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
# 打开 http://127.0.0.1:8000/docs
```

数据库路径由环境变量 `STEP_DB_PATH` 控制，默认 `./data/step_sheet.db`；
应用启动时自动建表并写入演示种子（10 个批次 B01–B10、4 个步骤、3 个展柜、
每步 1 份全批次通用稿）。

## 一键演示脚本

服务启动后，另开终端：

```bash
bash scripts/demo.sh                 # 默认 http://127.0.0.1:8000
BASE_URL=http://127.0.0.1:8000 bash scripts/demo.sh
```

脚本会先 `POST /api/admin/reset` 重置种子，然后按
**领单 → 报验通用稿 → 发布更正换稿（已报验步骤转回待验）→ 按新稿复检 →
第二份更正造成批次交叠冲突 → 冲突态报验被 409 拒绝 → 越界更正被 400 拒绝且
原单不变 → 定点更正解除冲突 → 终稿报验 → 查看历史记录** 的完整链路调用 21 次接口。

## 自动化自测

```bash
.venv/bin/python tests/selftest.py
```

150 项断言，覆盖：种子与 /docs、闭区间首尾边界（B02/B08/B09/B10）、
两份更正区间交叠列出冲突稿号、冲突暂停报验、六类非法发布全部 4xx 且原子回滚、
领单后换稿导致已报验步骤转回待验、其余步骤进度保留、旧记录保留、
已报验步骤再遇冲突、解冲突更正、SQLite 持久化，以及本次修复新增的：
**普通批次稿发稿即联动重算（冲突退回待验并列稿号、发稿失败原子回滚）、
一次列表查询中同柜多单始终对应同一份已生效状态且汇总与明细一致、
旧库启动升级纠正失真条目并保留报验记录与未受影响进度（幂等）**。
另有 `tests/concurrency_check.py`（真实 HTTP 多线程读写一致性压测）与
`tests/repro_bugs.py`（缺陷复现脚本，修复后全部通过）。

## 核心 API 一览

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/docs` | Swagger 交互文档（本地资源） |
| GET | `/api/health` | 健康检查 |
| GET/POST | `/api/batches` | 出厂批次列表 / 录入（`code` + 序号 `seq`） |
| GET | `/api/steps` | 保养步骤目录 |
| GET/POST | `/api/cabinets` | 展柜列表 / 录入（指定 `batch_code`） |
| GET | `/api/cabinets/{cabinet_no}/resolution` | 预览某柜各步当下可用稿 |
| GET | `/api/drafts?step_code=` | 步骤稿列表（含替代/被替代范围） |
| POST | `/api/drafts` | 新建普通稿（通用范围留空，或给首尾批次）；与受影响步骤状态同事务生效，返回重算明细 |
| POST | `/api/corrections` | **发布更正稿**：区间 + 点名替代同一步旧稿清单 |
| POST | `/api/orders` | 按柜号领步骤单，逐步解析稿 |
| GET | `/api/orders` / `/api/orders/{id}` | 单据列表 / 明细（含每步状态与冲突稿号） |
| POST | `/api/orders/{id}/items/{step_code}/report` | 报验（只收当下唯一可用稿号） |
| GET | `/api/orders/{id}/records` | 报验记录（只追加） |
| POST | `/api/admin/reset` | 重置为演示种子（仅演示/自测） |

## 业务规则与状态模型

- 批次范围用批次序号 `seq` 的**闭区间**表示（含首尾批次）；API 收发批次号 `B01`…，
  服务层换算为序号比较。
- 替代关系按**范围级**记录：更正稿 C 在 `[rs,re]` 内替代点名旧稿 O；
  区间之外 O 仍然有效（因此两份更正区间交叠时，交叠区会留下多份稿 → 冲突）。
- 更正发布前校验：稿号不重复、步骤存在、区间合法、每个被点名稿存在且**同一步**、
  更正区间完整落在每份被替代稿适用范围内；任一不满足即 4xx，不写库。
- 步骤项状态：`status` 为 `pending`（待验，冲突暂停时也是 pending）/ `reported`（已报验）；
  派生 `resolve_state` 为 `unique` / `conflict` / `no_draft`，`can_report` 仅在
  `unique` 时为 true。报验接口每次都实时重算，不以领单快照为准。
- **普通稿与更正稿一视同仁**：`POST /api/drafts`（普通/批次稿）与
  `POST /api/corrections`（更正稿）都在**同一事务**内完成「写稿 + 全量步骤单重算」，
  稿与受影响步骤状态一起生效；普通批次稿若与通用稿/既有稿在某批次交叠，同样产生
  多稿冲突。任一校验或写入失败即整体回滚，原稿、原单与原进度不变。
- **查单/列表读一致性**：`GET /api/orders`、`GET /api/orders/{id}` 在返回前于同一
  事务内按当下已生效稿核对条目快照，发现失真就地校正（仅改受影响条目），因此一次
  列表查询中的所有步骤与 `summary` 汇总必然对应同一份已生效状态，同柜多张单不会
  一张新稿、一张旧稿；未受影响进度与报验记录保留。
- **旧库升级**：应用启动（lifespan）时调用一次全量核对，纠正历史版本遗留的失真
  条目（典型为旧版普通稿不重算导致的“显示已报验、再报却被 409 拒”）。换稿或冲突
  步骤退回待验、冲突列出稿号并暂停报验；已报验且稿未变的步骤、未受影响步骤的进度，
  以及全部 `inspection_records` 报验记录与 `reported_draft_no` 历史指针均原样保留；
  升级幂等，状态本就正确时不产生写入。
- 重算规则：已报验且当下仍是同一份唯一稿 → 保留 `reported`；
  换稿 → 回 `pending` 指向新稿；冲突/无稿 → 回 `pending` 且 `resolve_state` 标记
  冲突/无稿，报验被 409 拦截；未涉及步骤不动。

## 目录结构

```
app/
  main.py        # FastAPI 路由、异常处理、本地 /docs、首页、启动旧库升级
  services.py     # 范围解析、替代校验、领单/报验/发稿/更正发布/全量重算/读时一致性核对
  db.py           # SQLite schema、连接、种子、重置与旧库升级
  schemas.py      # Pydantic 请求模型
  static/swagger/ # 随包 vendored 的 Swagger UI 5 资源（离线 /docs）
tests/selftest.py        # 150 项端到端断言（TestClient + 临时库）
tests/concurrency_check.py # 真实 HTTP 多线程读写一致性压测
tests/repro_bugs.py      # 本次缺陷复现脚本（修复后通过）
scripts/demo.sh   # 21 步真实 HTTP 全流程演示
Dockerfile        # python:3.11-slim + uvicorn，含健康检查
docker-compose.yml# 端口 8000 + 命名卷 + 健康检查
requirements.txt  # 已按实测版本钉版（含 httpx 供自测）
REPORT.md         # 交付报告：实现内容 / 实测结果 / 余项
```
