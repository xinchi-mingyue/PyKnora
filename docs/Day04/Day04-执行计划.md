# PyKnora Day04 执行计划（v0.8 修订版）

> 版本：**v0.8**（2026-12-04。v0.1 为 12-03 初稿；v0.3–v0.8 为按四位成员的评审意见与交叉检查逐轮修订，详见文末修订记录。**测量与接口细则以 `00-波次0契约对齐.md` 为准**）
> 项目路径：`D:\class_Model3\26-11-30\PyKnora`
> 仓库：https://github.com/xinchi-mingyue/PyKnora
> 起点：Day03 全部完成并合入 `master`（收口点 `master` = `cf01724`，**511 passed**，CI 三 job 全绿；评测集、基线、`docs/Day03/` 已交付）。Day04 开工时以 `dev` 最新提交为准，先 `git pull origin dev`。
> 依据：`Day04_学生实战讲义.md`、`Day04_PyKnora_Celery_异步入库教程.md`；本仓库 Day03 交付现状
> 本文件：Day04 的分工、波次与交付计划。**与讲义冲突时，以本文件的"本仓库适配"为准；与契约冲突时，先改契约再写代码。**

---

## 一、目标与定位

一句话：**把前三天的模块连成一个能运行、能演示、能测量的产品**——浏览器里粘贴令牌、建库、上传、问答、看引用、能取消，并且别人照文档能复现启动，性能优化有真实前后对照。

Day02 解决"知识与权限如何可靠管理"，Day03 回答"回答凭什么可信"，Day04 回答"**产品如何真正运行、部署和优化**"。

**今天的成功标准不是聊天截图好看，而是：**
1. 至少一个真实授权问答闭环（浏览器 → 真实检索 → 引用 → 取消），Mock 必须标注；
2. SSE 有明确终态，取消有服务端可查状态；
3. 另一台机器按文档能启动（Compose 基础设施 + 宿主机 API/worker）；
4. 性能优化是**实测瓶颈驱动**的，前后数据可复现，权限边界没被破坏。

**今天不等于 P0 发布评审**：完整 FR-001～FR-008 与 AC-01～AC-04 的验收汇总在 Day5。

---

## 二、前置条件（Day03 已交付，可直接复用）

| 能力 | Day03 成果（含 12-04 追加） | Day04 怎么用 |
|---|---|---|
| 代码结构 | 全部在 `app/`，接口无 `/api/v1` 前缀；**没有 `pyknora-migrate`**，迁移用 psql 手动应用 | 不新建 `src/pyknora/`，不搬前缀 |
| 问答链路 | `POST /conversations/{cid}/messages` 同步 JSON；管线在 `app/services/chat.py`（`_retrieve` → 证据门控 → 网关 → 引用校验 → 落库） | 在此基础上加 SSE，同一端点两种模式 |
| 运行状态 | `agent_runs` 表、`GET /agent-runs/{id}`、`POST /agent-runs/{id}/cancel`（进程内 `threading.Event`） | SSE 终态与取消状态复用，不重建状态机 |
| 可信引用 | `message_citations` + `quote_hash` + 落库前 8 类剔除 + 读取端点二次复核 | 引用事件与点击原文二次授权复用 |
| 证据门控 | `app/services/evidence.py` 五类规则；`CHAT_RETRIEVAL_MODE`（默认 keyword）+ `EVIDENCE_MIN_SCORE=0.13`（按 fusion 分布校准） | **门控先于流式**，abstained 是 SSE 的一种终态 |
| 检索 | `mode: keyword \| keyword_terms \| trgm \| fusion`，返回 `score`；默认 keyword | 性能归因的分阶段数据来源 |
| 文档重试 | G4：`POST /documents/{did}/retry`（重试当前 failed 版本，失败回写 `failure_reason`） | 与新的 jobs retry 并存，见 §5.8 |
| 评测 | `eval/rag_eval_set.json`（45 题）、`run_eval.py`（`--mode` 四选）、`baseline_config.yaml`、`results/` | Day04 性能基线锁定与质量回归 |
| 测试与 CI | **511 passed**；`lint / test / gitleaks` 三 job 全绿 | 新测试进 CI，保持全绿 |
| 数据库 | 13 张表 + `pg_trgm`；迁移 001–004；`docker-compose.yml` 已有 postgres 服务（`pyknora-db`、5433、卷 `pyknora_pgdata`） | 新增迁移 **005** 与 redis 服务 |
| 文档 | `docs/Day03/` 齐全；SAFE-03/07/09 等缺口已登记 | 写入 `09-遗留问题与Day5交接.md` |

**分支约定沿用 Day03**：从 `dev` 开 `feature/day04-<模块>` 分支；`dev` 不设保护，`master` 保护且只接收 `dev` 整体合并（PR + 三检查）；`archive` 冻结。合并检查点 12:00、16:00。

---

## 三、本仓库适配：与讲义参考仓库的差异（先看这一节）

讲义描述的是一个更完整的参考实现；本仓库在结构、接口和能力上仍不同。**不先对齐这些差异，今天会大面积返工。**

| 维度 | 讲义参考仓库 | 本仓库（当前 `dev`） | Day04 处理 |
|---|---|---|---|
| 代码目录 | `src/pyknora/` | `app/` | 所有实现落在 `app/`，不新建 `src/` |
| 接口前缀 | `/api/v1/...` | 无前缀 | 沿用现有路径，今天不改前缀 |
| 前端 | React 19 + Vite + TS | 无前端 | 今天新建，选原生静态页（见 §3.1） |
| SSE | 已有 6 种事件 + `id: N` | 同步 JSON，`stream` 参数未生效 | 今天实现，同一端点两种模式 |
| 身份 | JWT 会话（sessions 表） | **HMAC 令牌** `user_id.expire_at.signature` + `require()` | 沿用 HMAC，不引入 JWT/sessions 表 |
| 取消 | 进程内 `threading.Event` | 同为进程内 | 保留并登记多实例限制，不外置 |
| 入库 | Celery + Redis 异步 | 同步切片，上传即完成 | 今天接入 Celery（见 §五），时间不足按降级方案 |
| 迁移 | `pyknora-migrate` 命令 | psql 手动应用 001–004 | 新增 **005**；启动文档写真实 psql 命令 |
| 检索 | pgvector + pg_trgm 混合 + RRF | `keyword \| keyword_terms \| trgm \| fusion`，无向量列 | 继续不做向量，列为未实现交接 |
| Compose | postgres + redis 加固配置 | **已有** `docker-compose.yml`（仅 postgres） | **改造**：保留 postgres 服务与卷，新增 redis（见 §八） |
| 模型 | stub / ollama / openai | 仅 stub | 保留 stub 默认，真实模型可选但不作验收基线 |
| 错误格式 | `{"error":{...},"request_id"}` | `{"code","message"}` | 沿用现有字段，新增 `request_id` 与 `X-Request-ID` 头 |

### 3.1 本轮范围决定（需全组认同）

1. **前端用原生静态 HTML/CSS/JS**，放 `frontend/`，由 FastAPI 同源托管。理由：讲义"课堂参考栈"允许、零构建、异机复现最容易。React 列为可选进阶，不纳入今天。
2. **不引入 embedding / 向量列 / Rerank**。沿用现有四模式检索，向量检索列为未实现交接 Day5。
3. **SSE 同一端点两种模式**：`{"content":"...","stream":true}` 且 `Accept: text/event-stream` 返回 SSE；否则仍返回 JSON。事件流是唯一事实来源，不写第二套逻辑。
4. **Celery 异步入库纳入本轮**（配套教程已给完整落地方案），使"上传 → 排队/处理中 → ready"链路成立。若 16:00 前未跑通，启用降级方案：API 以 `CELERY_TASK_ALWAYS_EAGER=1` 启动、不起 worker，前端如实标注"同步模式"，优先保 SSE/Web/Compose。
5. **性能优化只做一项**，且必须由实测瓶颈驱动；没有改善允许提交"未改善、保留基线"。**Day03 已做过检索优化（trgm/fusion），今天不重做检索选型。**
6. **模型默认 stub**；演示可接真实模型，但性能与质量基线仍以 stub 为准，不混用。

---

## 四、本轮新增的数据模型与接口（契约 v0.6，基于 v0.5 递增）

### 4.1 迁移 005（`migrations/005_ingestion_jobs.sql`）

> ⚠️ **编号必须是 005**：004 已被 Day03 的 `004_day03_trgm.sql`（pg_trgm）占用。再建 004 会重演 Day03"本地库缺迁移大面积挂测试"的事故。

| 表 | 关键字段 | 用途 |
|---|---|---|
| `ingestion_jobs` | `id`、`workspace_id`、`document_id`、`document_version_id`、`status`、`attempt_count`、`error_code`、`error_message`、`created_at`、`updated_at` | 异步入库任务登记与状态查询（迁移 005 已合入 `dev`） |

**约束与约定**：
- 唯一约束 `(document_id, document_version_id)`：同一版本重复投递只累加 `attempt_count`；
- `status` 取值：`queued`、`running`、`ready`、`failed`；瞬时错误在 Celery 内部退避重试，不反映到业务状态；
- `updated_at` 在每个状态流转点维护，供"卡死任务"判定（方案 B）；
- `ingestion_jobs.status` 是异步执行的记录；文档状态在 `document_versions.parse_status`（`documents` 表没有 `status` 列），worker 两个都更新；对外口径仍是 Day02 的 `pending / ready / failed`（内部 `processing` 折叠回 `pending`）；
- 迁移必须可重复执行，CI 全量跑两遍验幂等。

### 4.2 接口补充（无 `/api/v1` 前缀）

| # | 方法 & 路径 | 行为 | 最低角色 |
|---|---|---|---|
| 1 | `GET /healthz` | 存活 + 数据库就绪；数据库不可达返回 503。现有 `GET /health` 不动 | 无 |
| 2 | `POST /conversations/{cid}/messages`（扩展） | `stream:true` + `Accept: text/event-stream` → SSE；否则 JSON | 成员 |
| 3 | `GET /jobs/{job_id}` | 轮询入库状态（带工作区校验） | 成员 |
| 4 | `POST /jobs/{job_id}/retry` | 失败/卡死任务重投，走同一投递函数；`queued/running` 且 `updated_at` 超 10 分钟视为卡死；活跃任务与 `ready` 幂等返回当前状态 | `document:write`（角色不足 403） |
| 5 | `GET /agent-runs/{run_id}` | 查询运行状态（Day03 已有） | 运行发起人 |
| 6 | `POST /agent-runs/{run_id}/cancel` | 取消运行（Day03 已有） | 运行发起人 |
| 7 | `POST /workspaces/{wid}/knowledge-bases/{kid}/documents`（扩展） | 导入新文档：登记 job、显式 commit 后投递，202 响应新增 `job_id` | `document:write` |
| 8 | `POST /documents/{did}/versions`（扩展） | 加新版本：同上，响应新增 `job_id` | `document:write` |

**安全约束**：`job_id` 与 `run_id` 都必须校验归属，非本人/跨工作区统一 404；合法身份但角色不足时，写操作 403、读操作 404（SEC-02）；引用打开仍走 Day03 的二次授权与 `quote_hash` 复核。

**与 G4 的关系**：`POST /documents/{did}/retry`（G4，Day02 补债）重试的是**文档版本索引构建**（当前 failed 版本，同步执行）；`POST /jobs/{id}/retry` 重试的是 **Celery 异步任务投递**。两者并存，互不替代；G4 成功后把该版本的 job 同步置 `ready`。文档写清，测试分开。

### 4.3 统一错误格式与请求追踪

沿用现有 `{"code": "...", "message": "..."}`，新增 `request_id` 字段与 `X-Request-ID` 响应头，新增 500 `internal_error` 兜底处理器与 503 `dependency_unavailable`（所有 code 一律小写）：

```
中间件：取 X-Request-ID（须匹配安全模式），否则生成 UUID4 → 写入 request.state → 响应回填
错误体：{"code": "not_found", "message": "知识库不存在或不可访问", "request_id": "req-xxx"}   # code 一律小写
```

**不允许**靠错误体区分"资源不存在"和"无权限"——跨工作区一律 404，防枚举。

### 4.4 SSE 事件的本仓库口径

| 事件 | 必需字段 | 前端行为 |
|---|---|---|
| `run_started` | `run_id`、`conversation_id`、`budget` | 显示进行中，启用取消按钮 |
| `token` | `text` | 用 `textContent` 追加，不按 HTML 解析 |
| `citation` | `citation_id`、`evidence_rank`、`document_id`、`chunk_id`、`kb_id`、`title` | 展示可点击来源。**点击时用 `chunk_id`**——`GET /citations/{cid}` 的 `cid` 是 `chunk_id`，`citation_id` 仅审计 |
| `run_completed` | `run_id`、`status`（completed/abstained）、`usage`（含 `provider`）、`message_id` | 结束读取 |
| `run_failed` | `run_id`、`error{code,message}` | 显示错误并结束 |
| `run_cancelled` | `run_id`、`status` | 标记已取消 |

**严格约束**：
- 终态（`run_completed`/`run_failed`/`run_cancelled`）**恰好一次**，之后不再有 `token`；
- 每条事件带递增 `id: N`；
- **证据门控在流式开始之前执行**（Day03 顺序不变：`_retrieve` → `evidence.gate()` → 生成）：门控判 abstained 时，`token` 只发固定拒答文案，然后 `run_completed(status=abstained)`；检索证据本身不推送，受限资料不进事件流；
- 引用在 `run_completed` 前完成落库校验，失败则整体降级 `abstained`；
- `budget` 字段本期**固定返回 stub 常量**（`{"max_duration_seconds":90,"max_output_tokens":2048,"max_evidence":8}`），仅作展示——**SAFE-09 仍未实现**（无逐 token 预算检查），在 `09-遗留问题` 登记，不得写成预算已生效；
- 真实模型是**可选项**（`CHAT_PROVIDER=openai`），8 条接入条件见契约 B8；默认与评测基线始终是 stub。

### 4.5 骨架清单（开工前先对照）

#### 目录骨架（标记：已有 / 待建）

```text
PyKnora/
├── app/
│   ├── main.py                         已有 → 加 X-Request-ID 中间件、托管 frontend/
│   ├── ingestion.py                    待建 → Celery app + ingest_document（成员五）
│   │                                          启动命令 celery -A app.ingestion 与此对应
│   ├── api/
│   │   ├── conversations.py            已有 → 加 SSE 分支（成员四）
│   │   ├── agent_runs.py               已有
│   │   ├── jobs.py                     待建 → GET /jobs/{id}、POST /jobs/{id}/retry（成员五）
│   │   └── （既有 workspaces / knowledge_bases / documents / search / citations）
│   ├── services/
│   │   ├── chat.py                     已有 → 管线改造为事件流（生成器）（成员四）
│   │   ├── ingestion_service.py        待建 → 任务业务逻辑（幂等/落库/切代次）（成员五）
│   │   └── （既有 chat_gateway / evidence / indexing / citations / search / document_versions）
│   ├── repositories/
│   │   ├── jobs.py                     待建 → ingestion_jobs 的 SQL（成员五）
│   │   └── （既有 chat / documents / indexing / knowledge_bases / memberships）
│   ├── config.py / errors.py           已有 → 加 redis_url、celery_task_always_eager
│   └── （本仓库无 migrate.py：迁移用 psql 手动应用，见 §8.3）
├── migrations/
│   ├── 001_init.sql / 002 / 003 / 004_day03_trgm.sql   已有
│   └── 005_ingestion_jobs.sql          待建（成员五）
├── docker-compose.yml                  已有（postgres）→ 改造：新增 redis 服务（成员五）
├── frontend/                           待建 → 原生静态页（成员二）
│   ├── index.html / app.js / styles.css
│   └── README.md                       同源托管说明
├── .env.example                        已有 → 补 redis 端口与 CHAT_PROVIDER 说明
├── tests/
│   ├── test_chat_sse.py                待建 → 终态恰好一次、断网、取消（成员四）
│   ├── test_jobs_api.py                待建 → 状态/重试/越权 404（成员五）
│   ├── test_ingestion.py               待建 → eager 幂等 + 真实 worker（成员五）
│   ├── test_api_contract.py            待建 → API-01～04（成员一）
│   ├── test_web_flow.py                待建 → 页面流程与状态机（成员二）
│   ├── test_perf_regression.py         待建 → 质量与安全回归（成员三）
│   └── （既有 Day02/Day03 全部 511 条测试）
├── eval/
│   ├── rag_eval_set.json / baseline_config.yaml   已有（只追加 `day04:` 顶层键，原键不动）
│   ├── results/day04_baseline_r1..r3.json       待建（成员三，三次运行）
│   └── results/day04_candidate_r1..r3.json     待建（成员三，三次运行）
└── docs/Day04/                          待建 → 9 份（组长成员五汇总）
```

#### 最小可运行顺序（缺一步都跑不通）

```
迁移 005
  → Celery app + ingest_document（先 eager）
    → 上传登记 job=queued → worker 跑完置 ready
      → GET /jobs/{id} 可轮询
        → SSE 端点返回 6 种事件 + 终态
          → 前端接入流、引用、取消
            → Compose 加 redis → 跑性能基线 → 选一项优化 → 质量安全回归
```

---

## 五、Celery 异步入库（配套教程落地）

### 5.1 为什么做，职责边界是什么

文档入库的慢活：读快照 → 解析 → 切片 → 写片段 → 构建索引代次 → 原子切换 active。同步放在 FastAPI 请求里，大文件会让请求超时、API 被慢 I/O 占满、失败无重试。

**Celery 只管可靠后台作业（摄取、重试、周期执行），不实现 Agent 推理状态机**；问答流式生成走 SSE，不经过 Celery。

> **本仓库任务体没有 embedding**：参考仓库的"调 embedding → 写向量库"在本仓库不存在（Day03 决定不引入向量），worker 的事务外慢活是 解析 → 切片 → 写 indexed_chunks → 建新代次 → 切 active 指针。

上传接口只做快事：事务内登记文档（processing）+ ingestion_jobs（queued）→ **事务提交后**投递任务 → 立刻返回。慢活由 worker 完成，前端轮询 `GET /jobs/{job_id}`。

### 5.2 学习路径：先做六个小实验（建议仓库外 `D:\celery-lab`）

教程 §二 是完全独立的小实验，不 import 本仓库任何模块，做完直接删掉。六步由浅入深：

| 步 | 内容 | 要建立的直觉 |
|---|---|---|
| 1 | `add.delay(2,3)` 打印 task_id 不是 5 | Producer 只投消息，Worker 才执行 |
| 2 | 三个必知行为 | worker 启动只导入一次代码（改完必须重启）；参数必须 JSON 可序列化（只传 UUID）；任务名是 broker 里的身份 |
| 3 | result backend + `task_track_started` | `PENDING` 不等于"在排队"；`delay()` 不能传 `countdown`，调度参数用 `apply_async` |
| 4 | `autoretry_for` / `retry_backoff` / `retry_jitter` | 只重试"再跑一次可能成功"的错误；解析失败等确定性错误立即失败 |
| 5 | `acks_late` + 确定性 task_id + SQLite 幂等 | 强杀 worker 后消息重投；相同 task_id 不会让 Redis 去重，防线是任务体里的 `existing` 查询 |
| 6 | `chain` 流水线 + broker 不可用的投递失败处理 | 上一步返回值塞进下一步第一个参数；投递失败要置 failed 并返回 503 |

**Windows 课堂环境**：worker 一律加 `--pool=solo`（默认 prefork 依赖 `fork`，Windows 没有）。

### 5.3 本仓库落地要点

- **文件位置**：Celery app + `ingest_document` 在 **`app/ingestion.py`**（与启动命令 `celery -A app.ingestion` 一致）；任务业务逻辑在 `app/services/ingestion_service.py`；SQL 在 `app/repositories/jobs.py`。
- **配置**：`redis_url`、`celery_task_always_eager`（仅测试为 true，生产必须 false），加在 `app/config.py`。
- **应用**：`Celery("pyknora", broker=...)`，`task_acks_late=True`、`task_ignore_result=True`、`broker_connection_retry_on_startup=True`。**不用 result backend**——状态全写 `ingestion_jobs`，因为 Celery backend 没有租户与权限概念。
- **投递**：`enqueue_ingestion(workspace_id, document_id, document_version_id)`，确定性 `task_id=f"ingest-{document_id}-{document_version_id}"`。**注意 `get_db()` 在请求结束后才 commit**：服务函数登记完版本与 job 后要显式 `conn.commit()`，再投递。`_enqueue_or_fail` 在 broker 不可用时置 failed、返回 503，不假装成功。
- **任务本体**：worker 调用现成的 `_index_new_version(conn, kb, version_id, filename, content)`，不改它的签名。短事务 1（`SELECT ... FOR UPDATE` 锁行 + 取原文 + 幂等检查，版本已 ready 则返回 `"reused"`）→ 短事务 2（savepoint 包裹建索引）→ 失败则回滚 savepoint、写 `parse_status=failed` 与 job `failed`。本仓库没有外部慢调用，不强行拆"事务外慢活"（见契约 C5）。
- **task_id 的真相**：相同 ID 不会让 Redis 丢弃重复消息，两条都会送达；最终防线是幂等检查 + 唯一约束，重复执行只返回 `"reused"`。

### 5.4 错误分类与状态机

```text
瞬时错误（httpx.HTTPError、OperationalError）→ 最多 3 次指数退避重试 → 耗尽才 failed
确定性错误（解析失败、无正文、格式不支持）→ 立即 failed，让用户重传

queued → running → ready
                ↘ failed → queued（POST /jobs/{id}/retry）
```

判断标准只有一句：**同样的输入再跑一次，结果会不会变？** 会变（网络超时、连接重置、死锁）→ 重试；不会变（文件损坏、无正文）→ 立即失败。

### 5.5 Redis 宕机的三种恢复方案

| 方案 | 状态 | 覆盖 | 遗留风险 |
|---|---|---|---|
| A：Redis 开 AOF `everysec` + `redis-data` 卷 | 纳入本轮 | broker 崩溃/重启后消息恢复，最多丢约 1 秒 | 数据卷被删、投递前就宕机 |
| B：`retry` 放宽到 `queued/running` 且 10 分钟未更新 | 纳入本轮 | 人工恢复任意卡死任务 | 依赖用户发现并报障 |
| C：celery beat 每 5 分钟定时清扫 | 进阶练习 | 全自动恢复 | 清扫本身失败需监控 |

**注意两份讲义的冲突**：Day04 讲义 §7.5 的 compose 示例里 Redis 是零持久化（`--save "" --appendonly no`），但 Celery 教程 §5.1/§5.5 明确已改为 AOF `everysec`。**以 Celery 教程为准**，采用 AOF。

方案 B 之所以安全：即使原消息还在队列里，重投产生的第二个任务也会被幂等检查拦下（返回 `"reused"`）——这是幂等设计的红利。

### 5.6 测试策略

- **默认 eager 模式**：`celery_task_always_eager=1`（经 `app/config.py` 环境变量注入），`apply_async` 在调用处同步执行，不需要 Redis/worker，可直接断言 chunks 落库。但它**跳过了 broker，不能证明异步链路正确**。
- **真实 worker 端到端**：`tests/test_ingestion.py::test_redis_worker_end_to_end`，用子进程起真实 worker（`--pool=solo`），关 eager，上传后轮询数据库到 `ready`；受 `TEST_REDIS=1` 环境门控，CI 里设了这个变量所以始终运行。
- **必测四类**：重复投递同一版本 → `"reused"` 且只有一个版本；worker 崩溃重投 → 无重复 chunks；上传新版本后旧任务才完成 → 不覆盖 active 指针；broker 不可用 → 503 + failed + 可 retry。
- **测试纪律不变**：全部测试连隔离库，**不连共享库 `pyknora`**；Celery worker 联调同理。

### 5.7 故障排查速查

| 现象 | 可能原因 | 处理 |
|---|---|---|
| 任务停在 `queued` | worker 未启动 / 连错 Redis / eager 配置不一致 | 核对两端 redis_url；看 worker 日志 |
| Windows 上 worker 启动即报错 | 用了默认 prefork 池 | 加 `--pool=solo` |
| 反复 `running→queued` | 瞬时错误退避重试中 | 看异常类型，查解析与数据库连通性 |
| 立即 `failed` | 解析/数据类确定性错误 | 看 `error_code`，修复文件后重传新版本 |
| 重投后出现重复版本 | 幂等键被改动或绕开 `enqueue_ingestion` | 检查是否有别的投递入口；task_id 必须确定性 |
| 上传接口直接 503 | broker 不可用时的设计行为 | 启动 Redis 后调 `/jobs/{id}/retry` |
| Redis 重启后停 `queued` | AOF 未生效或数据卷被删 | 确认 AOF；超 10 分钟调 retry 重投 |

### 5.8 与 G4 的边界（成员五必读）

| | G4：`POST /documents/{did}/retry` | 新：`POST /jobs/{job_id}/retry` |
|---|---|---|
| 对象 | 文档当前 `failed` **版本**的索引构建 | `ingestion_jobs` 里 failed/卡死的**队列任务** |
| 执行方式 | 同步（savepoint 包裹，立即返回结果） | 重新投递 Celery 任务 |
| 失败记录 | `document_versions.failure_reason` | `ingestion_jobs.error_code/error_message` |
| 用例 | `tests/test_retry.py`（8 条，已有） | `tests/test_jobs_api.py`（今天新建） |

---

## 六、SSE 流式与取消

### 6.1 同一端点两种模式

`POST /conversations/{cid}/messages`：
- 请求体 `{"content":"...","stream":true}` 且请求头 `Accept: text/event-stream` → `StreamingResponse`，media_type `text/event-stream`，带 `Cache-Control: no-cache`；
- 否则同步消费同一事件流，聚合成 JSON 响应。

**事件流是唯一事实来源**，不允许"流式一套逻辑、非流式另一套"。实现位置：`app/services/chat.py` 的管线改造为生成器（逐事件 yield），`app/api/conversations.py` 只做参数校验与事件序列化（`_wants_stream` + `_sse` + `StreamingResponse`）。

### 6.2 前端为什么用 `fetch` 不用 `EventSource`

`EventSource` 只支持 GET 且不能自定义请求头；本端点要 POST 且带 `Authorization: Bearer`（本仓库没有 `X-Workspace-ID` 头，工作区由路径里的 `wid` 加令牌里的成员关系确定）。分帧解析要点：按 `

` 切 buffer，处理跨块 UTF-8、多行 `data:`、注释心跳、异常 JSON；用 `textContent` 追加文本，避免把模型输出当 HTML 执行。

### 6.3 取消的四层链路

```text
用户点取消
  → POST /agent-runs/{run_id}/cancel
  → 服务端校验归属（非本人 404）
  → status == running 时置位进程内 threading.Event
  → 生成循环逐 token 检查标志
  → 落库 status="cancelled"（保留已生成部分）→ 推送 run_cancelled 终态
```

浏览器的 `AbortController.abort()` 只断浏览器连接，**不保证后端任务和模型费用停止**。取消用例直接驱动 chat 生成器，不经 HTTP 轮询，避免 sleep 偶发失败。

### 6.4 已知限制（如实登记，Day5 评审）

- 取消标志在**进程内注册表**，多实例部署失效；P0 为单进程 uvicorn，属后续迭代。
- 断线续传（`Last-Event-ID`）与心跳注释未实现，`id: N` 序号已为续传预留。
- **SAFE-09（超时/次数预算）仍未实现**：`budget` 字段为 stub 展示值，无逐 token 检查。
- SAFE-03（语义充分性判别器）、SAFE-07（历史消息撤权复查）沿用 Day03 缺口。

---

## 七、Web 页面与用户流程

页面最少包含：当前身份/工作区、知识库列表、上传入口与文档状态、问答框、回答区、引用区、取消按钮、错误提示。不做复杂 UI。

**必须打通的流程**：粘贴令牌 → 填工作区 `id` → 建/选知识库 → 上传文档（用 `job_id` 轮询 `GET /jobs/{id}`，`queued`/`running` 显示处理中）→ 提问（逐字显示）→ 点击引用打开原文（用 `chunk_id`，服务端重新授权）→ 取消并查状态。

**前端状态机**：`idle → running → completed/failed/cancelled/abstained`；终态后禁用发送、启用重试；错误状态清晰展示，不允许无限"生成中"。

**同源托管**：前端只使用**相对路径 + 本仓库实际路径**（无 `/api/v1` 前缀，如 `/conversations/...`、`/workspaces/...`），开发期由静态服务代理，生产期由 FastAPI 托管 `frontend/`。**不要把后端地址写死成 `http://localhost:8000`**，异机复现会失败。

---

## 八、Compose 部署与启动

### 8.1 运行时拓扑

```text
浏览器 → FastAPI（宿主机 uvicorn:8000）→ PostgreSQL 17 + pgvector（容器 pyknora-db，5433）
                                      → Redis 7（容器，Celery broker）
Celery worker（宿主机，--pool=solo）→ Redis + PostgreSQL
模型服务（stub / 外部 HTTP）由环境变量配置，密钥不进镜像
```

### 8.2 compose 改造（不是新建）

仓库已有 `docker-compose.yml`（postgres 服务：`pgvector/pgvector:pg17`、容器名 `pyknora-db`、宿主端口 5433、卷 `pyknora_pgdata`）。**成员五的任务是在此文件上改造：**

1. **postgres 服务保留现状不动**——卷、端口、容器名、凭据都不改，避免破坏已有数据和组内共享库用法；
2. **新增 redis 服务**（加固 + AOF）：
   - 镜像 tag+digest 双固定；端口只绑 `127.0.0.1`；
   - `command: ["redis-server", "--appendonly", "yes", "--appendfsync", "everysec"]` + 命名卷 `redis-data`；
   - `cap_drop: [ALL]`、`no-new-privileges`、`read_only` + tmpfs、`mem_limit`/`pids_limit`、healthcheck `redis-cli ping`；
3. 讲义里 postgres 的深度加固（非 root、read_only、`:?` 环境变量口令）**列为进阶，不强制**：改凭据会导致现有卷不可用，今天不冒这个险，在部署文档说明原因。

`.gitignore` 必须包含 `.env`、本地数据库导出、真实密钥与敏感日志。**这是本机教学演示配置，不是公网生产模板。**

**共享库纪律（沿用 Day03，写入 README）**：测试与 worker 一律连各自的隔离库；共享库 `pyknora` 只读评测 `run` 与联调演示，不跑测试、不跑 worker。

### 8.3 启动顺序（本仓库真实命令）

```bash
# 1. 基础设施（postgres 用现有服务，redis 是新增的）
docker compose up -d
docker compose ps

# 2. 迁移（本仓库没有 pyknora-migrate，按 README 的 psql 命令逐个应用）
docker exec -i pyknora-db psql -U postgres -d pyknora < migrations/005_ingestion_jobs.sql
uv run python scripts/check_db.py          # 14 张表 + pg_trgm

# 3. 环境
uv sync

# 4. 启动 API（终端 1）
uv run uvicorn app.main:app --port 8000

# 5. 启动 Celery worker（终端 2；Windows 必须 --pool=solo）
uv run celery -A app.ingestion worker --pool=solo --loglevel=info

# 6. 健康检查（契约 A5：/healthz 做数据库就绪检查；/health 是纯存活探针，两者都保留）
curl -i http://127.0.0.1:8000/healthz
```

**容器健康 ≠ 应用健康**；排错先看 `docker compose logs` 与 API/worker 日志。

**禁止**把 `docker compose down -v` 写进常规排错步骤——它会删数据卷（含 `pyknora_pgdata` 的全部业务数据）。

---

## 九、性能诊断与优化

### 9.1 顺序不可跳步

```text
固定条件（硬件/模型/数据/索引/并发）
  → 采集基线 → 拆分耗时与定位瓶颈
  → 最低复杂度的优化假设 → 只改一个主要因素
  → 重测性能 + 质量 + 安全 → 保留 / 调整 / 回滚
```

**性能更快但泄露权限、引用旧内容或降低 RAG 质量，属于失败的优化。**

### 9.2 指标与口径

| 指标 | 口径 |
|---|---|
| 文档解析耗时 | 文件提交到解析完成，不含排队时要注明 |
| Embedding 吞吐 | **不适用**（本仓库无 embedding），表格里如实写"不适用" |
| 检索 P50/P95 | 用 `run_eval.py` 的 `latency_ms`，至少 3 轮（三次运行，`_r1..r3`） |
| 问答 TTFT | HTTP 请求发出到首个 `token` 事件 |
| 问答总耗时 | 请求发出到终态事件 |
| 错误率 / Token 使用量 | 失败数÷总数；**Token 用量不适用**（`usage` 无 token 字段） |
| Recall@5 / 拒答 | Day03 固定评测集，不重标 |
| 引用 | **不出数字**：评测集无引用标注。改为 `quote_hash` 复核 + CIT-01/02，只报通过/不通过 |

三次运行、六个文件（基线与候选各 `_r1..r3`）。报告里两种口径都给：三轮各自的 p50/p95，以及合并后的 p50/p95。小样本 P95 不稳定，要同时给原始列表、中位数、最大值并说明局限。百分位用 nearest-rank，换工具时报告差异。两个门控变量只在测量的终端里设，**不写进 `.env`**。

### 9.3 优化候选（按本仓库实际瓶颈选）

| 观察证据 | 候选 | 本仓库适用性 | 安全代价 |
|---|---|---|---|
| 同一文件多次解析，解析耗时高 | 解析缓存 | ✅ 可选 | 键含内容摘要+解析器版本；撤权不能绕开 |
| 相同文本重复生成向量 | Embedding 缓存 | ❌ **不适用**（无 embedding） | — |
| 多个短片段逐个请求 | 批量向量化 | ❌ **不适用**（无 embedding） | — |
| 关键词与向量检索串行 | 并发检索 | ❌ **不适用**（单条 SQL，无双通道） | — |
| 上下文很长、首字慢 | 上下文预算 | ⚠️ stub 下意义有限，慎选 | 不能删掉支持关键结论的证据；必须重跑引用评测 |
| 同一检索反复执行同一问句 | **检索缓存** | ✅ 推荐——本仓库现实的候选 | 键必须含 **授权范围（version_ids）+ 检索模式 + 查询**，撤权/换版本即时失效；跨工作区绝不复用 |

**三条既有事实，选型时必须引用**：
1. 检索优化（trgm/fusion）是 Day03 已完成的工作，**今天不重做检索选型**；
2. Day03 实测检索 P50 约 41–65 ms（225 片段规模），若 TTFT 主要耗在其他环节，就如实选"不做检索侧优化"或"未改善、保留基线"；
3. 允许提交"未改善、保留基线"的结论，但必须解释测量结果——**不要为了用上某项技术而伪造瓶颈**。

### 9.4 实验记录（真实填写，不得冒充实测）

| 字段 | 内容 |
|---|---|
| 实验编号 / 代码 Commit | `perf-day04-01` / `<SHA>` |
| 数据集与索引版本 | Day03 冻结评测集（`f3012893…`）/ 当前索引 |
| 模型 / Prompt / Embedding | stub / `<版本>` / 不适用 |
| 环境与请求规模 | CPU/内存/容器配置；次数与并发 |
| 主要瓶颈 | 实测得到，不是猜的 |
| 选择的优化 / 变更内容 | 只改一个因素，对应 Commit |
| 实测基线 / 候选 | 真实数字 |
| 质量与安全回归 | Recall@5、引用、拒答、越权全填真实结果 |
| 保留/回滚决定 | 说明依据 |

---

## 十、五人分工与任务卡

| 人 | Day04 负责 | 评分要点 | 依赖 |
|---|---|---|---|
| **成员一** | 接口契约、身份与错误格式、请求追踪、安全回归 | FastAPI 集成 20 + 安全 | Day02 鉴权、Day03 引用 |
| **成员二** | Web 页面与用户流程、前端状态机、演示脚本 | Web 15 | SSE 端点、jobs 接口 |
| **成员三** | 性能基线与一项优化、质量安全回归、评测冻结 | 性能实验 15 | Day03 评测集与基线；**成员四 M4-1（量 TTFT 需要 SSE）** |
| **成员四** | SSE 事件协议、流式引用、取消传播与终态 | SSE/引用/取消 25（最重） | Day03 chat 管线 |
| **成员五** | Celery 异步入库、Compose 改造、CI、E2E、9 份文档收口 | Compose 15 + 工程闭环 | 全员 |

> 不强制按角色分工；人数不足可合并，但"SSE 终态"与"Celery 幂等"必须有明确负责人。

### 10.1 任务卡（每人 5 张；M1-3 拆成 a/b，M4-6 为可选）

#### 成员一 · 接口契约与安全

| # | 任务 | 产出 | 验收 | 时段 |
|---|---|---|---|---|
| M1-1 | 对照讲义 §4.1 核对现有接口路径与请求/响应结构，补 `request_id` 与 `X-Request-ID` 中间件，新增 `GET /healthz`（失败路径在端点内捕获，返回 503）与 500 兜底处理器 | `app/main.py`、`app/errors.py`、`tests/test_api_contract.py` | API-01～04 通过；七类错误响应（401/403/404/409/422/500/503）都带 request_id | W1 |
| M1-2 | 身份链路复核：**HMAC 令牌**（`user_id.expire_at.signature`）→ Principal；伪造签名/过期令牌/请求体 `user_id` 一律拒绝 | 测试 + 报告 | 伪造一律 401/404，不以请求体构造身份 | W1 |
| M1-3a | 越权——现有资源（KB、文档、引用、`run`、会话），现在就能写；另加 **SEC-02：合法身份、角色不足，写操作 403、读操作 404** | `tests/test_security.py` | SEC-01、SEC-02 通过；响应不含 B 的标题/正文 | W1–W2 |
| M1-3b | 越权——jobs：`GET /jobs/{id}`、`POST /jobs/{id}/retry`，等成员五的 jobs 接口 | `tests/test_security.py` | 跨工作区 404 不回显 error_message；无 `document:write` 调 retry → 403 | W2 |
| M1-4 | 撤权后旧引用、删除后旧 chunk、版本切换后旧代次 | 与 M4-3 对接 | CIT-02 通过，404 且不回显原文 | W2 |
| M1-5 | 安全汇总：API/SSE/缓存/引用四条泄露路径逐一取证 | `docs/Day04/07-质量安全回归报告.md`（合写） | 硬门槛 2、3 有证据 | W4 |

#### 成员二 · Web 页面与流程

| # | 任务 | 产出 | 验收 | 时段 |
|---|---|---|---|---|
| M2-1 | 静态页骨架：粘贴令牌、手填工作区 `id`、KB 列表、上传、文档状态 | `frontend/index.html`、`styles.css` | 浏览器可打开，粘贴令牌 + 填工作区后能建库 | W1 |
| M2-2 | 问答区接入 SSE：`fetch` + 分帧解析 + `textContent` 追加 | `frontend/app.js` | 逐字显示，多行 data/UTF-8 跨块不乱码 | W2 |
| M2-3 | 引用按钮 + 取消按钮 + 前端状态机 | `frontend/app.js` | 点引用用 `chunk_id`、二次授权；终态后按钮状态正确 | W2 |
| M2-4 | 上传后用响应里的 `job_id` 轮询 `GET /jobs/{id}`：`queued`/`running` 显示处理中，`ready`/`failed` 为终态 | `frontend/app.js` | 状态真实流转，失败可见 error_code | W3 |
| M2-5 | 演示脚本与页面截图、异机复现说明 | `docs/Day04/03-Web页面与用户流程.md`、`README.md` | 换机器按文档能打开页面 | W4 |

#### 成员三 · 性能与回归

| # | 任务 | 产出 | 验收 | 时段 |
|---|---|---|---|---|
| M3-1 | 冻结：评测集哈希、语料哈希、模型 stub、top_k、**两个 active 代次 ID**（commit 由 `run_eval.py` 自动记录） | `eval/baseline_config.yaml` 追加 `day04:` 顶层键 | 原九键不动；含代次 ID | W0 |
| M3-2 | 跑 Day04 基线：三次运行 `--mode fusion`，记录 `latency_ms` 的 p50/p95（分轮 + 合并）、TTFT | `eval/results/day04_baseline_r1..r3.json`、`docs/Day04/05-性能基线.md` | 数字可从 cases 重算；SSE 未就绪时 TTFT 写 N/A | W2 |
| M3-3 | 瓶颈归因 + 选型：`06` **只写前三节**（真实瓶颈 / 候选与理由 / 锁定版本），必须引用 M3-2 的实测数字；Embedding/并发类如实标"不适用" | `docs/Day04/06-优化选型与前后对比.md`（前三节） | 先量再选：检索在 TTFT 里占比不到 20% 就交"未改善、保留基线" | W2 |
| M3-4 | 实施优化 + 环境变量开关（名字在 `06` 定，写明是否需重启）+ 同条件复测三次 + 回填 `06` 后六节 | 代码 + `eval/results/day04_candidate_r1..r3.json` | 评审现场能切回基线 | W3 |
| M3-5 | 质量安全回归四条：Recall@5 逐题对比基线；引用 CIT-01/02；缓存安全（选了缓存才适用）；越权 404 不回显 | `tests/test_perf_regression.py`、`docs/Day04/07-质量安全回归报告.md` | 四条都有真实结果，退化如实记录 | W4 |

#### 成员四 · SSE、引用与取消

| # | 任务 | 产出 | 验收 | 时段 |
|---|---|---|---|---|
| M4-1 | 同一端点两种模式：`app/services/chat.py` 管线改造为事件生成器 + `app/api/conversations.py` 的 `_wants_stream`/`_sse`/`StreamingResponse` | 两个文件 | SSE 与 JSON 走同一事件流；门控在流式之前 | W1 |
| M4-2 | 6 种事件 + `id: N`；终态恰好一次、之后无 token；abstained 时 token 为固定拒答文案 | `tests/test_chat_sse.py` | SSE-01/02/04 通过 | W2 |
| M4-3 | citation 事件与引用二次授权：点击时重新查权限与 `quote_hash`；**`chunk_id` 才是 `GET /citations/{cid}` 的入参** | 与成员一对接 | CIT-01/02 通过 | W2 |
| M4-4 | 取消四层链路：cancel 接口 → 进程内标志 → 逐 token 检查 → 终态落库 | `tests/test_chat_sse.py`（取消用例直接驱动生成器） | SSE-03 通过；`GET /agent-runs/{id}` 为 cancelled | W3 |
| M4-5 | 异常/超时/断网：stub 网关抛错得 `run_failed`，断网后终态可查；`budget` 按 stub 常量返回并注明未强制 | `docs/Day04/02-SSE事件协议与取消.md` | 不给无限"生成中"；SAFE-09 登记不瞒报 | W3 |
| M4-6（可选） | 真实模型接入（`CHAT_PROVIDER=openai`），8 条接入条件见契约 B8；主线先用 stub 做通，拿不到 key 就不做 | `app/services/chat_gateway.py` | 默认与评测基线仍是 stub；配置了但不可用返回 `run_failed`，不静默回退 | W3 |

#### 成员五 · Celery、部署与集成

| # | 任务 | 产出 | 验收 | 时段 |
|---|---|---|---|---|
| M5-1 | 迁移 005 ✅ 已合入；`jobs` 仓储 + `GET /jobs/{id}`、`POST /jobs/{id}/retry`；`scripts/issue_dev_token.py` | `app/repositories/jobs.py`、`app/api/jobs.py`、`scripts/issue_dev_token.py` | 可重复执行；401/403/404 正确；活跃任务 retry 幂等返回；与 G4 用例分开 | W1 |
| M5-2 | Celery app（`app/ingestion.py`）+ `enqueue_ingestion` + `ingest_document`（包 `_index_new_version`）；导入与加新版本两条路径都建 job、**显式 commit 后**投递；eager 先跑通 | `app/ingestion.py`、`app/services/ingestion_service.py`、`pyproject.toml` + `uv.lock` | 重复投递返回 `"reused"`，只有一个版本；eager 下 Day02 现有测试不改就过 | W2 |
| M5-3 | 真实 worker 端到端 + 故障注入（停 Redis → 503 → 起 Redis → retry → ready） | `tests/test_ingestion.py`、`tests/test_jobs_api.py` | `TEST_REDIS=1` 下通过 | W3 |
| M5-4 | `docker-compose.yml` 改造（`db` 服务不动，新增 redis 加固 + AOF）+ 前端同源托管（`app/main.py`，等 M1-1 合入后）+ `.env.example` + README 启动命令 + 部署文档 | `docker-compose.yml`、`app/main.py`、`.env.example`、`docs/Day04/04-部署说明与故障排查.md` | 另一组按文档能复现；不删卷；共享库纪律写入 | W2–W3 |
| M5-5 | CI（加 redis 服务容器、`TEST_REDIS=1`）、全量回归、E2E、9 份文档汇总、硬门槛自查、检查点 tag、评审演示 | `.github/workflows/ci.yml`、`docs/Day04/` | 全绿；6 条门槛逐条有证据 | W4 |

### 10.2 关键路径与并行关系

```text
M5-1 迁移 005 ─→ M5-2 Celery（eager）─→ M5-3 真实 worker ─┐
                                                        ├─→ M2-4 前端状态 ─→ M5-5 E2E
M4-1 SSE 端点 ─→ M4-2/3 事件与引用 ─→ M4-4 取消 ─────────┤
M1-1 契约与 request_id ─→ M1-3/4 安全 ────────────────────┤
M4-1 SSE 端点 ─┐（量 TTFT 需要）
M3-1 冻结配置 ─→ M3-2 基线 ─→ M3-3/4 优化 ─→ M3-5 回归 ───┘
M5-4 Compose 改造可并行（不依赖 SSE/Celery 完成）
```

**最先动的三件（W0）**：M3-1 冻结配置、M5-1 迁移 005、M4-1 SSE 分支。
**最晚收口的三件（W4）**：M5-5 全量回归与文档、M3-5 质量安全回归、M1-5 安全汇总。

### 10.3 时段容量对齐

| 标签 | 时段 | 可承载 | 说明 |
|---|---|---|---|
| W0 | 08:30–09:30 | 冻结配置、迁移骨架、契约核对 | 只做定义与骨架 |
| W1 | 09:45–12:00 | SSE 端点、迁移 005、页面骨架、接口契约 | 上午主战场 |
| W2 | 14:00–15:50 | 事件协议、Celery、性能基线、前端接入 | 下午主战场 |
| W3 | 16:00–16:50 | 取消、真实 worker、前端状态、优化实施 | 不再开新功能 |
| W4 | 17:00–18:00 | 评审、补文档、硬门槛自查 | 只收口 |

**执行规则**：W1/W2 是优先级与目标窗口，不是硬截止；到 W3 仍未完成的功能停止开发，转为已知缺口写进 `09-遗留问题与Day5交接.md`；12:00 与 16:00 两次合并检查点，CI 不绿不进 `dev`。

---

## 十一、波次推进（按讲义时间表）

### 第1节 08:30–09:30 · FastAPI 集成
- 契约核对、身份链路、`request_id`、接口清单；`/docs` 对照讲义 §4.1。
- 保存 2 个正常请求 + 2 个权限错误请求（401/404）的真实响应证据。
- **检查点**：跨工作区资源 ID 不能读到正文或标题。

### 第2节 09:45–10:45 · SSE 与 Web
- 同一端点两种模式、6 种事件、分帧解析、取消传播、引用二次授权。
- 构造模型中途异常（stub 抛错），前端必须收到 `run_failed`。

### 上午自主实践 11:00–12:00 · 打通垂直切片
- 启动服务 → 串联已索引文档与问答 → curl/脚本验证 SSE → 取消/异常/无权限三场景。
- **上午最低验收**：浏览器能操作授权 KB；已入库文档能带引用问答；无证据不编造；无权限不能读受限引用；每次问答有 `run_id`。
- **上午没打通就下午优先补集成，不许跳过去做缓存实验。**

### 第3节 14:00–14:50 · Docker Compose
- 改造 compose 加 redis，按 §8.3 启动宿主机 API/worker，健康检查通过。
- 验证数据卷：`docker compose restart postgres` 后数据不丢。
- 让另一组按 README 复现（不展示 `.env` 密钥）。

### 第4节 15:00–15:50 · 性能诊断与优化
- 冻结条件 → 跑基线 → 归因 → 选一项 → 只改一个因素 → 重测性能+质量+安全。
- 没改善允许交"未改善、保留基线"，但必须解释测量结果。

### 下午自主实践 16:00–16:50
- 完整启动 → 基线 → 实施优化 → 复测 → 填实验记录与回滚方式。

### 评审 17:00–18:00
- 现场演示 8 步（见 §十三）；交叉评审换工作区、旧引用、错误流、超时、缓存安全。

---

## 十二、交付物清单

### 12.1 代码

```
app/main.py                      X-Request-ID 中间件、托管前端
app/ingestion.py                 Celery app + 任务定义
app/api/conversations.py         SSE 分支
app/api/jobs.py                  状态与重试
app/api/agent_runs.py            已有，复用
app/services/chat.py             管线事件流改造
app/services/ingestion_service.py 任务业务逻辑
app/repositories/jobs.py         ingestion_jobs SQL
app/config.py / errors.py        redis 配置、request_id
frontend/                        原生静态页
migrations/005_ingestion_jobs.sql
docker-compose.yml               改造：新增 redis
```

### 12.2 测试与评测

| 文件 | 内容 |
|---|---|
| `tests/test_chat_sse.py` | 终态恰好一次、断网、取消、异常 |
| `tests/test_jobs_api.py` | 状态/重试/越权 404 |
| `tests/test_ingestion.py` | eager 幂等 + 真实 worker |
| `tests/test_api_contract.py` | API-01～04 |
| `tests/test_perf_regression.py` | 质量与安全回归 |
| `eval/results/day04_baseline_r1..r3.json` / `day04_candidate_r1..r3.json` | 真实前后对照，各三次运行 |

### 12.3 文档（`docs/Day04/`，9 份，带负责人）

| # | 文档 | 负责人 |
|---|---|---|
| 1 | `01-接口契约与状态码.md` | 成员一 |
| 2 | `02-SSE事件协议与取消.md` | 成员四 |
| 3 | `03-Web页面与用户流程.md` | 成员二 |
| 4 | `04-部署说明与故障排查.md` | 成员五 |
| 5 | `05-性能基线.md` | 成员三 |
| 6 | `06-优化选型与前后对比.md` | 成员三 |
| 7 | `07-质量安全回归报告.md` | 成员一 + 成员三 |
| 8 | `08-AI协作记录.md` | 全员，成员五汇总 |
| 9 | `09-遗留问题与Day5交接.md` | 成员五 |

**评分 100 分**：FastAPI 与业务集成 20 + SSE/引用/取消 25 + Web 15 + Compose 15 + 性能实验 15 + 质量安全回归与文档 10。

---

## 十三、六条硬门槛与验收方式

| # | 门槛 | 怎么验 |
|---|---|---|
| 1 | 浏览器完成至少一个真实授权问答闭环 | 现场演示 8 步；用 Mock 必须标注"未通过真实链路验收" |
| 2 | 跨工作区内容不通过接口、模型上下文、缓存、引用泄露 | `tests/test_security.py`；换工作区用户取引用 → 404 且不回显原文 |
| 3 | 流式有明确结束或错误状态，不无限"生成中" | `test_chat_sse.py` 终态恰好一次；异常场景收到 `run_failed` |
| 4 | 取消有服务端可查询的最终状态 | `POST /agent-runs/{id}/cancel` 后 `GET` 为 `cancelled` |
| 5 | 按文档可复现启动，真实密钥不提交 | 另一组按 README 启动；gitleaks 全绿 |
| 6 | 性能有前后真实数据与质量安全回归 | `results/` 基线与候选各三轮 JSON + `06-优化选型与前后对比.md` + `07-质量安全回归报告.md`；无改善也要说明 |

### 必做集成用例（讲义 §10.2）

`API-01` 健康检查 / `API-02` 授权建库 / `API-03` 跨区 404 / `API-04` 上传状态可见 / `SSE-01` 正常问答 / `SSE-02` 模型中途失败 / `SSE-03` 用户取消 / `SSE-04` 断网后终态可查 / `CIT-01` 合法引用 / `CIT-02` 撤权旧引用 404 / `SEC-01` 伪造工作区 ID / `DEP-01` 重启 postgres 后数据持久 / `PERF-01` 优化前后可追溯 / `REG-01` 优化后固定评测集无退化。

### 演示脚本（8 步）

1. 展示运行中的 postgres/redis 容器、宿主机 API/worker 进程与健康检查；
2. 打开页面，粘贴令牌、填工作区 `id`；口头说明这是 Mock 身份入口；
3. 建库，上传《员工手册v2》，看状态到 `ready`；
4. 问发薪日，展示回答与引用（已接 SSE 则展示逐步输出）；
5. 点引用看原文定位；
6. 发慢问答，点取消，查 `GET /agent-runs/{id}`；
7. 换工作区用户取上一条引用，展示 404；
8. 展示优化前后表格、性能收益与回归结果。

**不要用真实企业机密或真实生产密钥做演示数据。**

---

## 十四、CI 与测试纪律

- CI 继续跑 `lint / test / gitleaks`；新测试必须进 `tests/`，全绿才算完成。
- 模型默认 stub，CI 不依赖真实 API；`run_eval.py` 不进 CI（耗时/依赖语料），评审前本地跑并提交结果。
- 取消与预算用例直接驱动 `app/services/chat.py` 的事件生成器，避免线程与 sleep 轮询造成偶发失败。
- 性能测试记录必须填真实数字；stub 模型的性能不能当真实模型表现；没打通链路就写"未开始"。

### 分支与合并节奏（沿用 Day03）

| 项 | 约定 |
|---|---|
| 分支名 | `feature/day04-<模块>`，从 `dev` 切出，开工前 pull |
| `dev` | 不设保护，但**走 PR、CI 绿再合，不直推**；唯一例外是组长对 `docs/Day04/` 的纯文档修订；CI 红 30 分钟内修或 revert |
| `master` | 保护：PR + `lint`/`test`/`gitleaks` + 分支最新；只接收 `dev` 整体合并 |
| 禁止 | force push；`docker compose down -v` 当常规排错 |
| 合并检查点 | 12:00、16:00，全量测试绿 + 分支最新 |
| 冲突处理 | 迁移文件、`app/main.py`、`docker-compose.yml`、`docs/Day04/` 由成员五统一解 |

**PR 描述三行**：改了什么 / 怎么验的（命令、测试名、结果）/ 已知缺口。

---

## 十五、三个最容易踩的坑

- **迁移编号从 005 开始**：004 已被 `004_day03_trgm.sql` 占用。新迁移写 004 会直接重演 Day03 成员一"本地库缺迁移、18 条测试 `UndefinedTable`"的事故。全员本地库开工第一件事：应用 005，跑 `scripts/check_db.py`。
- **别为了用上技术而伪造瓶颈**：本仓库检索有 `keyword|keyword_terms|trgm|fusion` 四模式但**没有向量**，讲义的"并发检索/Embedding 批量"在本仓库不适用；检索优化 Day03 已做，今天不重做。若实测没有真实瓶颈，就交"未改善、保留基线"。
- **Celery 的可靠性靠幂等，不靠 broker**：`at-least-once` 是前提，重复投递是常态。相同 `task_id` 不会让 Redis 去重；真正的防线是幂等检查 + 唯一约束。改动幂等键或绕开 `enqueue_ingestion` 另开投递入口，会直接造成重复版本。

---

## 十六、边界与不做的事

- 完整向量检索（pgvector + RRF + Rerank）、多数据源路由、Agent 工作流：不在今天范围；
- 应用/前端镜像容器化、跨进程取消、断线续传与心跳：列为已知缺口交接 Day5；
- 高级视觉设计、多智能体平台、复杂分布式调度：不做；
- 同时做缓存 + 批量 + 并发 + 上下文预算：不做，只选一项；
- 模型配置（可选接真实模型演示）、URL 导入、更多文件格式：PRD 要求但不在今天；未实现的必须在 `09-遗留问题与Day5交接.md` 登记，不能把教学产品说成"P0 全部完成"。

**已知未实现项（如实交接）**：前端 SSE 接入由本轮补齐（完成前仍是非流式）；取消为进程内 `threading.Event`（多实例失效）；**SAFE-09 超时/次数预算未实现（`budget` 字段为 stub 展示值，无强制）**；rerank 未实现；证据语义充分性判别器（SAFE-03）未实现；历史消息撤权复查（SAFE-07）未实现；应用/前端镜像未容器化；断线续传与心跳未实现；向量检索未实现。

---

## 十七、风险与待办

| # | 风险 | 应对 |
|---|---|---|
| 1 | Celery + 前端 + SSE 三线并行，16:00 前跑不通 | 启用降级：API 以 `CELERY_TASK_ALWAYS_EAGER=1` 启动、不起 worker，前端标注"同步模式"，优先保 SSE/Web/Compose |
| 2 | Redis AOF 与讲义 §7.5 示例冲突 | 以 Celery 教程为准，用 AOF everysec；在部署文档说明差异 |
| 3 | 性能优化没有真实瓶颈 | 允许"未改善、保留基线"，如实解释测量 |
| 4 | 静态前端异机复现失败（写死地址） | 只用相对路径；验收要求另一组按 README 复现 |
| 5 | 取消多实例失效 | 明确登记，P0 单进程，Day5 评审项 |
| 6 | job/run 越权 | 统一 404，不回显标题/正文；纳入硬门槛 2 |
| 7 | 新迁移编号撞车（写成 004） | 本计划已定死 005；开工检查含 `check_db.py` |
| 8 | compose 改造破坏现有 postgres 卷 | postgres 服务保留现状，只新增 redis；深度加固列为进阶 |

---

## 十八、修订记录

| 版本 | 日期 | 改了什么 |
|---|---|---|
| v0.8 | 2026-12-04 | **本地，待推送**。交叉检查后订正 9 处与契约不一致的措辞："登录"改为粘贴令牌（§一、演示脚本）；降级方式改为 eager 启动（§3.1、§十七）；结果文件名改 `_r1..r3`（§4.5、§12.2）；删去本仓库没有的 `X-Workspace-ID`（§6.2）；轮次与门控变量的说明（§9.2） |
| v0.7 | 2026-12-04 | **本地，待推送**。把成员一到四的评审结论同步进执行计划：§4.2 接口表补两条上传路径、jobs retry 的幂等与 403、G4 联动；§4.3 补 500/503；§4.4 补 `chunk_id`、`message_id`、`usage.provider`、真实模型可选；§7 流程改为粘贴令牌 + 手填工作区；§10.1 成员一到四的任务卡按各自最新任务文件重写（M1-3 拆 a/b、M1-1 补 `/healthz` 与 500、M2-1/M2-3/M2-4、M3-3/4/5、M4-3，新增可选 M4-6） |
| v0.6 | 2026-12-04 | **本地，待推送**。按成员五自身任务复核同步：§4.1 幂等键列名；§5.3 投递参数、任务本体改为调用现成的 `_index_new_version`、写明 `get_db()` 的提交点；§5.6 门控变量名；§8.3 `check_db` 14 张表、健康检查 `/healthz`；§10.1 成员五任务卡按契约 v1.7 重写；§14 `dev` 不直推（组长纯文档除外）。以 `00-波次0契约对齐.md` v1.7 为准 |
| v0.5 | 2026-12-04 | **待推送**。按成员三《任务勘误清单》同步 6 处：§9.2 字段名 `latency_ms`、Token 用量不适用、引用不出数字；§4.5 `baseline_config.yaml` 追加顶层键；§10 依赖补 M4-1→M3-2、M3-1/M3-2 口径；§13 硬门槛 6 补 `07`。测量细则以 `00-波次0契约对齐.md` v1.6 §5 为准 |
| v0.4 | 2026-12-04 | 订正 §4.3 错误体示例：code 用本仓库的小写 `not_found`，不是讲义的 `RESOURCE_NOT_FOUND` |
| v0.3 | 2026-12-04 | 按契约 v1.2 订正一处事实错误：文档状态在 `document_versions.parse_status`，不在 `documents.status`（§4.1）。其余以 `00-波次0契约对齐.md` v1.2 为准 |
| v0.2 | 2026-12-04 | **修订**（复核 Day03/12-04 实际仓库状态后纠正）：① 新迁移编号 004→**005**（004 已被 `004_day03_trgm.sql` 占用）；② 起点状态更新（417→**511** passed、`master=cf01724`/`dev=766a9c7`、检索四模式含 fusion 与 keyword_terms）；③ 启动命令换成本仓库真实命令（去掉参考仓库的 `pyknora-migrate`/`--locked`/`--all-packages`，改 psql 迁移 + `uv run`）；④ Celery app 定位统一定死 `app/ingestion.py`（与 `-A app.ingestion` 对应）；⑤ compose 任务从"新建"改为"改造现有 `docker-compose.yml`"（保留 postgres 服务与 `pyknora_pgdata` 卷，新增 redis 加固+AOF）；⑥ M1-2 身份链路改为 HMAC 令牌（本仓库无 JWT/session）；⑦ 任务体去掉 embedding/向量库（本仓库无），改为 解析→切片→写代次→切 active；⑧ SSE 增加"门控先于流式"与 abstained 文案约束；`budget` 定为 stub 展示值并登记 SAFE-09；已知缺口清单补 SAFE-09；⑨ 新增 §5.8 G4 与 jobs retry 的边界；⑩ §9.3 候选表标注 Embedding/并发类不适用、新增检索缓存候选与三条既有事实；⑪ 病句（§七 前端路径）与错别字（团长→组长）修复；⑫ 共享库纪律写入 §5.6/§8.2；⑬ 骨架清单与 `app/` 实际文件对齐（无 `migrate.py`、`docker-compose.yml` 已有） |
| v0.1 | 2026-12-03 | 初稿：基于 Day04 讲义与 Celery 教程，按 Day03 计划风格生成；含本仓库适配差异、契约 v0.6、六步 Celery 实验落地、五人任务卡、时段对齐、9 份文档、六条硬门槛 |
