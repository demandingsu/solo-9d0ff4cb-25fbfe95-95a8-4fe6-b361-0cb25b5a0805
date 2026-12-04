# 交付报告：巡展保养员步骤单 —— 普通稿联动重算 / 查单读一致性 / 旧库升级修复

日期：2026-12-04　工作目录：`/workspace`　分支：`main`（基线提交 `4f9d1b1 initial: platform archive`）

本次在既有“按柜号领步骤单”服务上做缺陷修复，不改变既有 API 路径与数据模型，
只修正**发稿联动、读一致性、旧库失真**三类问题，并补齐并发健壮性。

---

## 一、问题定位（修复前实测复现）

| 编号 | 缺陷 | 根因 | 现象 |
|---|---|---|---|
| B1 | 新增**普通批次稿**与通用稿冲突，旧步骤单仍显示「已报验」，再报却被拒 | `create_plain_draft` 只 `INSERT drafts` 后 `commit`，**不重算** `order_items`；只有更正稿触发 `reevaluate_all_items` | 单据条目仍是 `reported/unique/旧稿`、`summary.conflict=0`，但报验接口实时重算发现两稿冲突 → `409 step_not_reportable`，呈现“显示能报、报了被拒”的失真 |
| B2 | 更正发布期间查列表，同柜两张单可能一张新稿、一张旧稿 | 读路径直接返回 `order_items` 存储快照，未与当下已生效稿对齐；多单/多步骤在不同语句读取，缺少同一事务边界 | 一次列表响应内各单条目可能对应发布前后不同状态，`summary` 也可能与明细不符 |
| B3 | 旧库中已存在的失真步骤单不会自愈 | 无启动升级/迁移逻辑，历史快照永久停留 | 升级到新代码后，旧单仍显示过期状态，直到人工干预 |

复现脚本 `tests/repro_bugs.py`：修复前 B1 明确失败（条目仍 `reported/unique`），
修复后全部通过。

## 二、修复内容（代码改动）

### 1. 普通稿与受影响步骤状态在同一事务一起生效（B1）
`app/services.py::create_plain_draft` 改为「只读校验 → `BEGIN IMMEDIATE` →
插入普通稿 → `reevaluate_items` 全量重算 → `commit`」，与更正稿完全同构：

- 普通批次稿与通用稿/既有稿在某批次交叠 → 该步退回 `pending` + `resolve_state=conflict`，
  `conflict_draft_nos` 列出全部冲突稿号，`can_report=false` 暂停报验；
- 普通稿成为新的唯一可用稿（换稿）→ 退回 `pending` 指向新稿；
- 已报验且当下仍是同一份唯一稿、以及未涉及的步骤 → 进度原样保留；
- 任一校验/写入失败 → `rollback`，原稿、原单、原进度不变（错误码 `draft_publish_failed`）；
- 响应在稿对象外附加 `changes[] / changes_count`，逐条给出 from/to 与中文原因。

### 2. 统一的单条目重算内核（B1/B2/B3 共用）
把原先只服务更正稿的重算逻辑抽成纯函数：

- `_desired_item_state(res, current)`：按当下解析（`unique/conflict/no_draft`）
  与条目当前进度计算“应有状态”。规则集中一处，普通稿、更正稿、读时核对、旧库升级
  全部复用，保证语义一致；**只改 `order_items` 快照，绝不触碰
  `inspection_records` 报验记录与 `reported_draft_no` 历史指针**。
- `_item_drifted / _load_item_rows / reevaluate_items`：支持全量或按单重算，
  返回变化明细；`reevaluate_all_items` 保留为兼容别名。

### 3. 查单/列表读一致性核对（B2）
- `GET /api/orders/{id}`：返回前 `reconcile_order_items` 在**单事务**内核对并校正
  该单，再读出 `items` 与 `summary`，二者必然对应同一份已生效状态。
- `GET /api/orders`：`list_orders` 在**一个 `BEGIN IMMEDIATE` 事务**内完成
  “全量核对 → 逐单读取”，保证一次列表查询里同柜多张单、所有步骤与汇总都基于同一份
  已生效状态，杜绝新旧稿混合视图。
- 写事务统一 `BEGIN IMMEDIATE`（新增 `begin_immediate` 辅助），发布全程持写锁、
  原子提交；读连接在提交前后都只能看到完整状态。

### 4. 旧库启动升级（B3）
`app/db.py::upgrade_existing_orders` 在 `app/main.py` 的 lifespan 中
（`init_db + seed_demo` 之后）执行一次全量核对：

- 纠正历史版本遗留的失真条目（换稿/冲突退回待验、冲突列稿号暂停报验）；
- 保留全部报验记录、`reported_draft_no` 指针与未受影响步骤的进度；
- **幂等**：状态本就正确时零写入，第二次执行校正条数为 0；校正条数会打印到启动日志。

### 5. 并发健壮性（实测中发现并修复）
真实多线程 uvicorn 下，SQLite 默认 `check_same_thread=True` 会在连接跨线程使用时
抛 500。`app/db.py::connect` 改为 `check_same_thread=False`——每请求经 `get_db()`
取得独立连接，不存在两线程共享同一连接，关闭该限制安全。

> 数据模型（8 张表）、API 路径、请求/响应字段均未变更；冲突/无稿/换稿的既有
> 409 语义与“报验只收当下唯一稿号”规则保持不变。

## 三、实际改动文件

```
app/services.py  重算内核抽取；普通稿发稿联动重算（同事务、失败回滚）；
                 BEGIN IMMEDIATE；读时一致性核对（按单 + 列表单事务）
app/db.py        connect 关闭 check_same_thread；新增 upgrade_existing_orders 旧库升级
app/main.py      lifespan 接入启动升级并打印校正条数；更新 /docs 业务规则说明
README.md        同步普通稿联动、读一致性、旧库升级与新测试说明
tests/selftest.py           新增场景 3（普通稿联动/失败原子/列表一致性）、
                            场景 4（旧库升级纠正+幂等+记录保留），107 → 150 项断言
tests/concurrency_check.py  新增：真实 HTTP 多线程读写一致性压测
tests/repro_bugs.py         新增：B1/B2 缺陷复现（修复后通过）
tests/selftest_output.txt   重生成（150 PASS；该文件被 .gitignore 忽略）
tests/demo_run.log          重生成：21 步真实 HTTP 演示日志
```

## 四、实测结果（本沙箱真实执行）

环境：Linux 6.8、Python 3.11.2；无 Docker/容器引擎（限制见第五节），
用 `python -m venv` + `get-pip.py` 引导并按 `requirements.txt` 钉版安装
fastapi 0.115.6 / pydantic 2.14.4 / httpx 0.28.1 / uvicorn 0.34.0。

### 1. 自动化自测 `tests/selftest.py`：150/150 通过，0 失败

- 原 107 项（种子/边界/交叠冲突/失败原子/换稿回退/持久化）**无回归全通过**；
- 新增场景 3（43 项中的主体）断言：普通稿 B04–B06 与通用稿在 B05 交叠后，
  已报验 POWER 立刻 `reported→pending/conflict`、稿号 `[D-POWER-G01, T-PD-S1]`、
  `can_report=false`；同柜两单解析状态一致；汇总与明细吻合；冲突报验 409 回列稿号；
  不涉及本柜批次的普通稿不动 LIGHT 的 `reported` 进度；重复稿号 409 后稿库/冲突集合/
  记录数全部不变（原子回滚）；
- 新增场景 4：先构造“旧版本直接插普通稿不重算”的失真库（条目 `reported/unique`
  而实际两稿冲突），重启应用后 POWER 自动校正为 `pending/conflict` 并列稿号，
  `reported_draft_no` 历史指针与全部报验记录保留，未受影响的 LIGHT 仍 `reported`，
  再次查询状态稳定（幂等）。

### 2. 缺陷复现 `tests/repro_bugs.py`：修复后全部通过

修复前 B1 输出 `status=reported resolve=unique ... conflicts=[]`（失真），
修复后输出 `status=pending resolve=conflict conflicts=['D-POWER-G01','P-SCOPED-01']`，
再报通用稿 `409 step_not_reportable` 且不新增记录，`summary.conflict=1`。

### 3. 真实 HTTP 并发一致性压测 `tests/concurrency_check.py`

对运行中的 uvicorn：4 个读线程高频 `GET /api/orders`（含逐单明细），1 个写线程
串行发布 3 份更正 + 2 份普通稿，同柜 4 张单。断言每次响应内
(a) 同柜同步骤跨单的稿解析维度（`resolve_state/active_draft_no/冲突稿号`）完全一致；
(b) 每张单 `summary` 与 `items` 明细严格吻合。

```
完成：列表/明细响应核对 90~160 次，覆盖单据 72~128 单次
✓ 所有响应内同柜跨单状态一致、汇总与明细吻合，无新旧稿混合视图
✓ 终态：4 张单 POWER 均为唯一稿 CC-03，GLASS 均为普通稿冲突
服务端日志：无 error / traceback / 500
```

### 4. 真实旧库升级实测（任务点名场景）

备份随仓库的 `data/step_sheet.db`，用独立连接模拟旧版本插入一份 B04–B06 的
POWER 普通稿但不重算（制造 `reported/unique/CORR-DEMO-03` 的失真快照，而 B05
实际已有 `CORR-DEMO-03` 与普通稿两份有效稿），再以该库启动 uvicorn：

```
[startup] 已校正 1 个与当下已生效稿不一致的历史步骤条目
GET /api/orders/1 →
  summary: {total:4, reported:1, pending:3, conflict:1, no_draft:0}
  POWER   pending conflict conflicts=[CORR-DEMO-03, LEGACY-PLAIN-POWER] can_report=False
          reported_ptr=CORR-DEMO-03（历史指针保留）
  LIGHT   reported unique  D-LIGHT-G01（未受影响，进度保留）
  GLASS / CLIMATE 维持原 pending/unique
GET /api/orders/1/records → 4 条报验记录全保留：
  D-POWER-G01 → D-LIGHT-G01 → CORR-DEMO-01 → CORR-DEMO-03
再次启动升级校正条数 = 0（幂等）
```

### 5. 全流程演示 `scripts/demo.sh`：exit=0

21 次真实 HTTP 调用 = 19 个 2xx + 1 个预期 `409 step_not_reportable`
+ 1 个预期 `400 range_outside_replaced`，与既有设计一致（日志见 `tests/demo_run.log`）。
另手工验证普通稿发布返回 `changes_count=1`、原因“发稿后出现多稿冲突…”，
以及普通稿重复稿号 409 后稿库数量、冲突集合、报验记录数均不变。

### 6. /docs 与静态资源

`GET /docs` → 200，引用本地 `/static/swagger/swagger-ui-bundle.js`（1,806,268B）
与 `swagger-ui.css`（205,828B），页面 jsdelivr 外链数 0，离线可用；
`/openapi.json` 含全部路径；`/api/health` → 200。

### 7. 配置与静态校验

`py_compile` 全部通过；`docker-compose.yml` 经 PyYAML 解析，服务 `step-api`、
`8000:8000`、`STEP_DB_PATH=/data/step_sheet.db`、命名卷 `step-data:/data`、
healthcheck 均完整；Dockerfile 启动命令与本机实测一致
（`uvicorn app.main:app --host 0.0.0.0 --port 8000`）。

## 五、余项与已知限制

1. **Docker 实机启动仍待带容器引擎的环境复验**：本沙箱无 docker/podman，
   未实际执行 `docker compose up --build`（不谎称已构建）。已做等价验证：
    compose/Dockerfile 解析通过、依赖同版本安装、启动命令与健康检查逻辑一致、
   应用在本机 uvicorn 上跑通全部测试与压测。有 Docker 时执行：
   ```bash
   docker compose up --build
   docker compose run --rm step-api python tests/selftest.py
   bash scripts/demo.sh          # 另开终端
   ```
2. **读时核对采用“校正并持久化”策略**：`GET` 接口在发现快照失真时会写回修正
   （单事务、仅改受影响条目）。这保证后续读取与汇总始终正确、且让旧库自愈；
   代价是纯读请求在首次发现漂移时产生一次写。演示/单馆规模下无性能问题；
   若未来要求读绝对不写，可改为只读派生视图（不回写），语义等价。
3. **无鉴权/多用户、无步骤增删接口、无批量导入**：沿用基线限制；
   `/api/admin/reset` 仍可清库，生产化应加保护。
4. **并发写规模**：SQLite + 每请求独立连接 + 30s busy timeout + `BEGIN IMMEDIATE`，
   多写者串行化、读不阻塞；高并发写场景建议后续迁移 PostgreSQL。
5. **未做 git commit**：按约定仅在用户明确要求时提交，当前改动保留在工作区。

## 六、结论

三类缺陷均已修复并经自动化、真实 HTTP、并发压测与真实旧库升级四重实测验证：
**自测 150/150 通过、原 107 项零回归、并发 90~160 次响应零混合、旧库失真条目
启动即纠正且报验记录与未受影响进度完整保留、失败发布严格原子回滚**。
普通稿与更正稿现在遵循同一套“发稿即同事务重算、冲突列稿号暂停报验、
读路径同事务核对”的规则，一次列表查询的所有步骤与汇总稳定对应同一份已生效状态。
