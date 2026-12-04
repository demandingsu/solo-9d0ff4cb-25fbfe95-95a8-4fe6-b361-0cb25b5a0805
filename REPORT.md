# 交付报告：巡展保养员按柜号领步骤单（FastAPI + SQLite + Docker Compose）

日期：2026-12-04　工作目录：`/workspace`　分支：`main`（基线提交 `6e86c90 initial: platform archive`）

---

## 一、需求理解与实现对照

| 需求（原话要点） | 实现位置 | 落地方式 |
|---|---|---|
| 巡展保养员按柜号领步骤单 | `POST /api/orders`（`app/main.py`）、`services.create_order` | 入参 `cabinet_no`；建单时按步骤目录逐步解析稿，返回整单与每步状态 |
| FastAPI 做 API | `app/main.py`（306 行） | FastAPI 0.115.6，路由按 4 个 tag 分组，自动 OpenAPI |
| SQLite 保存出厂批次、步骤稿、报验记录 | `app/db.py`（232 行） | 8 张表：`batches / steps / cabinets / drafts / supersessions / orders / order_items / inspection_records`，外键开启，索引齐全 |
| 每步先发通用稿 | `db.SEED_GENERIC_DRAFTS` + `seed_demo` | 4 个步骤各 1 份 `kind='generic'`、适用范围 NULL=全批次的通用稿（`D-POWER-G01` 等），启动幂等播种 |
| 更正稿仅在给定批次范围内替代点名的一份或多份同一步旧稿 | `POST /api/corrections`、`supersessions` 表、`resolve_effective_drafts` | 更正稿自带闭区间；`replace_draft_nos` 点名 ≥1 份旧稿；替代关系按**范围级**落库（old/new/区间），解析时用 `NOT EXISTS` 按批次判定旧稿是否在该批次被替代 |
| 范围含首尾批次 | 全部区间比较用 `<= / >=`（seq 整数） | 自测专测 B02（C1 起）、B08（C1 止/C2 起）、B10（C2 止）等端点 |
| 范围须落在每份被替代稿适用范围内 | `services.publish_correction` 校验 | 对每个点名旧稿做 `old_rs <= corr_rs and corr_re <= old_re`（NULL 端按 ±∞），违反返回 `400 range_outside_replaced` 并回带双方范围 |
| 领单时取本柜批次适用且未被替代的稿；余下多份列出冲突稿号、暂停该步报验 | `create_order` + `item_to_dict` + `submit_report` | 解析结果分 `unique / conflict / no_draft`；冲突项 `resolve_state=conflict`、`conflict_draft_nos=[...]`、`can_report=false`；报验接口实时重算，非唯一即 `409 step_not_reportable` 并回列稿号 |
| 报验只收该柜该步当下唯一可用的稿号 | `services.submit_report` | 每次报验实时解析（不以领单快照为准）：非唯一→409；稿号不等→`409 draft_mismatch` 并回带 `expected_draft_no`；通过才追加 `inspection_records` 并把项置 `reported` |
| 更正发布后，已报验步骤若换稿或遇冲突就转回待验，其余步骤保留进度 | `reevaluate_all_items`（与发布同事务） | 遍历全部单据条目：reported 且仍是同一份唯一稿→保留 `reported`；换稿→`pending`+新 `active_draft_no`；冲突/无稿→`pending`+`resolve_state` 标记并暂停；未命中条目不更新。响应 `changes[]` 逐条给出 from/to 与中文原因 |
| 发稿失败则沿用原单与进度 | `publish_correction` 事务 + 自测 | 全部语义校验在任何写入前完成；写入与重算在一个事务，异常 `rollback`。自测用 6 类非法发布验证稿库计数、单据状态、记录数全部不变 |
| Docker Compose 启动，在 /docs 演示 | `Dockerfile`、`docker-compose.yml`、`app/static/swagger/` | `docker compose up --build` 暴露 8000、命名卷持久化 `/data`、健康检查；`/docs` 使用随镜像打包的 Swagger UI 5 资源（不依赖外网 CDN）；`scripts/demo.sh` 提供 21 步真实 HTTP 演示 |
| 收尾核对实际改动，自测批次交叠和领单后换稿，写明实现、实测、余项 | 本报告 + `tests/selftest.py` + 日志快照 | 见下 |

## 二、实际改动清单（本次新建，`git status` 均为未跟踪文件；未执行 commit）

```
/workspace
├── app/
│   ├── __init__.py            # 包标识
│   ├── db.py                  # SQLite schema(8 表+索引)、连接、幂等种子、演示重置
│   ├── schemas.py             # 7 个 Pydantic v2 请求模型（含 min_length=1 替代清单）
│   ├── services.py            # 777 行：范围解析/包含校验/领单/报验/更正事务/全量重算/预览
│   ├── main.py                # 306 行：19 个路由、BizError 与 sqlite 异常处理、本地 /docs、中文首页
│   └── static/swagger/        #  vendored Swagger UI 5：bundle.js(1,806,268B)+css(205,828B)
├── tests/
│   ├── selftest.py            # 544 行，107 项端到端断言（TestClient + 每场景临时 SQLite）
│   ├── selftest_output.txt    # 最近一次自测完整输出快照（107 PASS）
│   └── demo_run.log           # 真实 uvicorn 上 demo.sh 的 1025 行完整响应日志
├── scripts/demo.sh            # 136 行，21 步 curl 全流程演示（含预期 4xx 断言式展示）
├── Dockerfile                  # python:3.11-slim，钉依赖层缓存，HEALTHCHECK，CMD uvicorn
├── docker-compose.yml         # 服务 step-api：8000:8000、STEP_DB_PATH=/data、命名卷、健康检查
├── requirements.txt            # fastapi 0.115.6 / uvicorn[standard] 0.34.0 / pydantic 2.14.4 / httpx 0.28.1
├── .dockerignore / .gitignore  # 排除 .venv、data、__pycache__、日志与输出快照
├── README.md                   # 启动、演示、自测、API 一览与状态模型说明
└── REPORT.md                   # 本报告
```

运行期产物（已被 `.gitignore` 忽略）：`.venv/`（65M，本机实测环境）、`data/step_sheet.db`（演示库）、`app/__pycache__/`。

### 关键设计决策

1. **批次用 `(code, seq)` 双字段**：API 与种子用可读批次号 `B01…B10`，闭区间比较用单调 `seq`，避免字符串排序错误；区间端点全部含首尾。
2. **替代是“范围级”而非“稿级”**：`supersessions(old, new, rs, re)` 表达“更正 C 仅在该区间内替代 O”。因此同一份通用稿可被两份区间不同/交叠的更正分别替代；交叠区自然产生多稿冲突，正是需求要检测的情形；定点更正可以只在一个批次上同时替代两份冲突稿。
3. **两维状态模型**：`order_items.status` 只表示作业进度 `pending=待验 / reported=已报验`（冲突暂停中的步骤按需求“转回待验”仍为 `pending`）；`resolve_state` 表示当下稿可用性 `unique/conflict/no_draft`；`can_report` 为派生布尔。报验权威判定在服务端实时重算，前端/单据快照只用于展示。
4. **报验记录只追加**：更正回退不删改 `inspection_records` 与 `reported_draft_no` 历史指针，满足可追溯。
5. **发布原子性**：校验只读先行，随后“插更正稿 → 插替代关系 → 重算全部条目 → commit”同一事务；任何异常 rollback 并转成 500/业务错误。
6. **`/docs` 本地化**：默认 FastAPI 文档依赖 jsDelivr CDN；已把同版本 `swagger-ui-dist@5` 的 bundle/css 放入 `app/static` 并自定义 `/docs` 路由挂载，容器内与离线环境均可打开交互文档（实测资源 200、MIME 正确）。

## 三、实测结果（均在本沙箱真实执行）

### 1. 环境准备

- OS：Linux 6.8（Debian 系），Python **3.11.2**；用户 uid=1001，**无 root/sudo**；初始无 pip、无 FastAPI、无 Docker。
- 网络可达 PyPI（`pypi.org` 返回 200）。用 `python3 -m venv --without-pip` + 官方 `get-pip.py` 引导出 `/workspace/.venv`，并按 `requirements.txt` 钉版安装成功：
  `fastapi 0.115.6 | pydantic 2.14.4 | httpx 0.28.1 | uvicorn 0.34.0`。

### 2. 自动化自测：`tests/selftest.py`

命令：`./.venv/bin/python tests/selftest.py`（最终代码、含本地化 /docs 改动后复跑）

```
== 场景 0：服务、/docs 与种子数据 ============  18 项 PASS
== 场景 1：批次交叠 / 闭区间边界 / 领单冲突 /
          失败回滚 / 解冲突 ==================  67 项 PASS
== 场景 2：领单后换稿 / 已报验转回待验 /
          其余保留 / 再冲突 / 持久化 ==========  22 项 PASS
结果：107 项通过，0 项失败（exit=0）
```

两个指定自测主题的关键断言均通过，摘录：

- **批次交叠**：`T-C1` 范围 B02–B08 替代 `D-POWER-G01`；`T-C2` 范围 B05–B10 替代同一通用稿。
  - B02→唯一 `T-C1`（含首）；B08→`["T-C1","T-C2"]` 冲突（C1 含尾且 C2 含首）；
  - B05→冲突 `["T-C1","T-C2"]`；B09→唯一 `T-C2`；B10→唯一 `T-C2`（含尾）；B01→通用稿；
  - 对 B05 柜领单：POWER `status=pending / resolve_state=conflict / conflict_draft_nos=[T-C1,T-C2] / can_report=false`；
  - 冲突态用任一稿报验均 `409 step_not_reportable`，响应回列冲突稿号；同单 LIGHT 报验成功（冲突不连坐）；
  - `T-C3` 仅 B05 点名同时替代 T-C1/T-C2（区间 [5,5] 落在两者 [2,8]/[5,10] 内）→ B05 恢复唯一 T-C3；
    而 **B08 仍为 T-C1/T-C2 冲突**，证明替代严格限定在给定范围。
- **领单后换稿**：柜 T-SWAP（B03）领单 → POWER 报 `D-POWER-G01`、LIGHT 报 `D-LIGHT-G01`（2 条记录）；
  发 `S-POWER-S1`（B01–B05 替代通用稿）后，发布响应 `changes` 仅 1 条：POWER `reported→pending`、
  `active_draft_no=S-POWER-S1`，原因“更正换稿：已报验步骤转回待验”；LIGHT 仍 `reported/D-LIGHT-G01`；
  旧记录与 `reported_draft_no=D-POWER-G01` 保留；用旧稿报验 `409 draft_mismatch`（expected S-POWER-S1），
  用新稿报验成功（记录 3 条）；再发交叠稿 S2（B03–B04）后，已报验 S1 的步骤变为
  `pending + conflict [S-POWER-S1,S-POWER-S2]`（即“转回待验”且暂停报验）；
  冲突期间一次越界更正（B01–B09 替代范围仅 B01–B05 的 S1）被 `400 range_outside_replaced` 拒绝，
  冲突集合与 3 条记录不变；S3（仅 B03 替代 S1/S2）解除冲突并报验成功（记录 4 条）；
  新建第二个 TestClient 打开同一 SQLite 文件，单据、状态、4 条记录、S1/S2/S3 稿全部完整（持久化通过）。
- **失败原子性**：越界范围、异步骤点名（POWER 更正点名 LIGHT 稿）、稿不存在、区间倒置、
  稿号重复（409）、空替代清单（422）共 6 类非法发布后，稿库数量不变、无失败稿号落库、
  报验记录数不变、原单冲突/进度原样。

### 3. 真实 HTTP 全流程：uvicorn + `scripts/demo.sh`

以与容器相同的启动命令 `/workspace/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000`
在后台启动，执行 `bash scripts/demo.sh`（exit=0，完整输出 `tests/demo_run.log`）。21 次调用的 HTTP 序列：

```
0 重置            200
1 health          200
2 batches         200
3 steps           200
4 cabinets        200
5 drafts          200
6 领单 CAB-201    201   → order id=1 (WO-20261204060045-2771, 批次 B05)
7 报验 POWER/通用稿 200
8 报验 LIGHT       200
9 发 CORR-DEMO-01(B02–B08 替代通用) 201
   → changes[0]: POWER reported→pending, active=CORR-DEMO-01
10 查单           200  (POWER pending/unique/CORR-DEMO-01；LIGHT 仍 reported)
11 按 CORR-DEMO-01 复检 200
12 发 CORR-DEMO-02(B05–B10 替代通用) 201
13 查单           200  (POWER pending/conflict, 冲突稿号 [CORR-DEMO-01, CORR-DEMO-02])
14 冲突态报 CORR-DEMO-01 → 409 step_not_reportable（resolution.draft_nos 回列两份）
15 越界更正(B01–B10 点名 CORR-DEMO-01[B02–B08]) → 400 range_outside_replaced
    错误信息明确：“更正范围 B01~B10（序号 1~10）必须落在被替代稿 CORR-DEMO-01 的适用范围内 [B02 ~ B08]”
16 查单           200  (POWER 仍为 [CORR-DEMO-01,CORR-DEMO-02] 冲突；LIGHT 仍 reported)
17 发 CORR-DEMO-03(仅 B05，点名替代 01+02) 201
   → changes: POWER conflict→unique, active=CORR-DEMO-03
18 查单           200  (POWER pending/unique/CORR-DEMO-03)
19 按 CORR-DEMO-03 报验 200
20 报验记录       200  (4 条：通用稿 POWER 初检、LIGHT、CORR-DEMO-01 复检、CORR-DEMO-03 终检；旧记录全保留)
```

合计 19 个 2xx + 1 个预期 409 + 1 个预期 400，与设计完全一致。

### 4. 页面与静态资源实测

- `GET /docs` → **200**，HTML 引用 `/static/swagger/swagger-ui-bundle.js` 与 `/static/swagger/swagger-ui.css`，页面无 jsdelivr 引用；
- `GET /static/swagger/swagger-ui-bundle.js` → 200 `text/javascript`，1,806,268 字节；
  `swagger-ui.css` → 200 `text/css`，205,828 字节（CSS 内图标均为 data-URI，自包含）；
- `GET /redoc` → 200（保留 FastAPI 默认 CDN 版）；`GET /` 中文演示首页 → 200；`GET /openapi.json` → 200，含全部新路径。

### 5. SQLite 落库核对（演示库 `data/step_sheet.db`，直接查询）

```
batches 10 | steps 4 | cabinets 3 | drafts 7 | supersessions 4
orders 1 | order_items 4 | inspection_records 4
替代链：
  D-POWER-G01(id5) ← CORR-DEMO-01(id9)  区间 seq 2..8  (B02..B08)
  D-POWER-G01(id5) ← CORR-DEMO-02(id10) 区间 seq 5..10 (B05..B10)
  CORR-DEMO-01(id9) ← CORR-DEMO-03(id11) 区间 seq 5..5  (B05)
  CORR-DEMO-02(id10) ← CORR-DEMO-03(id11) 区间 seq 5..5  (B05)
报验记录稿号序列：D-POWER-G01 → D-LIGHT-G01 → CORR-DEMO-01 → CORR-DEMO-03
```

### 6. Docker Compose 交付物的校验与限制（如实说明）

- 本沙箱**没有任何容器运行时**：`docker / podman / nerdctl / ctr / docker-compose` 均不存在，
  无 `/var/run/docker.sock`、`DOCKER_HOST` 未设置，且当前用户 uid=1001 无 sudo、无法安装引擎。
  因此**未能在本机实际执行 `docker compose up --build`**（不谎称已构建）。
- 已做的等价验证：
  - `docker-compose.yml` 经 PyYAML 解析通过：服务 `step-api`、`8000:8000`、`STEP_DB_PATH=/data/step_sheet.db`、
    命名卷 `tour-exhibit-step-data`、healthcheck 完整；
  - Dockerfile 的运行命令与本机实测命令完全相同（`uvicorn app.main:app --host 0.0.0.0 --port 8000`），
    且 `requirements.txt` 钉版依赖已在同版本 Python 3.11  venv 中实际安装并跑通全部测试与演示；
  - Dockerfile 健康检查的 `python -c "urllib ... /api/health"` 逻辑与已验证的 `/api/health` 一致；
  - `.dockerignore` 已排除 `.venv/data/.git/__pycache__/日志`，`app/static`、`tests/selftest.py`、`scripts/demo.sh` 会进入镜像。
- 在有 Docker 的环境执行以下命令即可完成最终验收（预计构建需访问 PyPI）：

  ```bash
  cd /workspace
  docker compose up --build
  # 浏览器打开 http://localhost:8000/docs ，或：
  docker compose run --rm step-api python tests/selftest.py
  bash scripts/demo.sh
  ```

## 四、余项与已知限制

1. **Docker 实机启动待在带 Docker 的环境复验**：本沙箱无容器引擎，镜像构建/Compose 启动未实际执行；
   应用本身、依赖版本、启动命令、健康检查与 Compose 配置均已逐项等价验证。
2. **无鉴权/多用户**：按题面为内网演示与作业 API，未加登录、权限与操作审计（报验人字段为自由文本）；
   `/api/admin/reset` 可清库，生产化时应移除或加保护。
3. **步骤目录为种子固定 4 步**：目前通过 `steps` 表维护，未提供步骤增删接口（题面只要求按步骤发稿/报验）；
   新增步骤可直接插表或后续补 `POST /api/steps`。
4. **批次/展柜录入接口已具备但无批量导入**；批次序号 `seq` 需调用方保证与批次号顺序一致（已有唯一约束与重复校验）。
5. **`/redoc` 与 `/docs` 的 favicon 仍有一个 FastAPI 官方 CDN 图标外链**：不影响 Swagger 功能与离线渲染
   （核心 JS/CSS 已本地化）；如需完全离线零外链，可再 vendor 一个 favicon 并替换链接。
6. **并发写**：SQLite + 每请求独立连接 + 30s busy timeout，更正发布为单事务；高并发场景建议后续加
   `BEGIN IMMEDIATE` 或切换 PostgreSQL。当前演示/单馆保养规模无问题。
7. **未做 git commit**：按约定仅在用户明确要求时提交；当前全部成果在工作区未跟踪状态，
   可随时 `git add` 后提交（提交信息可按仓库规范附带 Co-Authored-By）。

## 五、结论

题面全部业务规则均已实现并有自动化与真实 HTTP 双重实测支撑：**107/107 自测断言通过**，
**21 步 curl 演示状态码与业务结果全部符合预期**，两个指定重点（**批次交叠冲突**、
**领单后换稿回退**）在 `tests/selftest.py` 场景 1/2 中分别完整覆盖，
失败发布原子性、范围级替代、闭区间边界、进度保留与 SQLite 持久化均有断言与日志证据；
Docker Compose 与离线 `/docs` 已按交付标准写好，仅剩在具备 Docker 的环境执行一次 `docker compose up --build` 的最终复验。
