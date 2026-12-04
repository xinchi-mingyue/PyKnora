# PyKnora — 可信知识问答系统（Day 1 设计与计划）

**一句话**：PyKnora 是一个"只回答有证据、只回答有权限"的企业知识问答系统。P0 要完成"上传 → 检索 → 带引用回答 → 可核实"这条最小闭环，范围是 PRD 的 **FR-001～FR-008**。

> 本仓库目前只有 Day 1 的六份设计文档，**还没有代码**。P0 之外的功能（持续采集、跨文档分析、Wiki、浏览器集成等）属 P1/P2，不在本轮范围。

---

## 1. 六份文档

| # | 文件 | 内容 | 版本 |
|---|---|---|---|
| 1 | [docs/Day01/01-需求复盘.md](docs/Day01/01-需求复盘.md) | 需求复盘：背景、目标用户与痛点、P0 目标、P0 功能范围、非 P0 功能、核心流程、关键非功能需求、验收标准、风险与待确认 | v0.4 |
| 2 | [docs/Day01/02-用户故事.md](docs/Day01/02-用户故事.md) | 用户故事：角色、26 条故事（正常/异常/越权验收）、两条用户旅程、页面规划、待确认清单 | v0.3 |
| 3 | [docs/Day01/03-系统架构.md](docs/Day01/03-系统架构.md) | 系统架构：五层架构、四个后端模块与五个开发责任区、入库与问答两条流程、可信要求落点、架构风险 | v0.3 |
| 4 | [docs/Day01/04-任务分解.md](docs/Day01/04-任务分解.md) | 任务分解：WBS、51 张任务卡、依赖图、五个阶段、五列需求追踪矩阵、项目风险 | v0.7 |
| 5 | [docs/Day01/05-技术决策记录.md](docs/Day01/05-技术决策记录.md) | 技术决策：ADR-001～007、待讨论项 T1～T17、技术选型不能改变的底线 | v0.5 |
| 6 | [docs/Day01/06-AI协作记录.md](docs/Day01/06-AI协作记录.md) | AI 协作记录：定位与边界、协作形态、人工把关与纠错留痕、待补记录 | v0.4 |

---

## 2. 建议阅读顺序

**01 → 02 → 03 → 04 → 05 → 06**

- **01** 先确定"做什么、不做什么、怎样算完成"——它是后面五份的需求基线。
- **02** 把 FR 翻译成"谁、在什么场景、要什么价值、怎样算做对了"。
- **03** 回答"系统分成哪几块、数据怎么流动、为什么这样分就能做到可信"。
- **04** 把架构拆成可开发、可验收的任务卡，并给出依赖与排期建议。
- **05** 记录技术选型与理由（目前全部是初步建议，未定稿）。
- **06** 记录人与 AI 怎么协作、哪里出过错、怎么改的。

如果只读两份：**01 + 04**（需求基线 + 任务清单）。

---

## 3. 待老师确认（动手前先看这一节）

### 3.1 四个口径问题（最优先，直接影响验收）

| # | 问题 | 出处 | 确认前怎么处理 |
|---|---|---|---|
| 1 | "通过提问诱导 AI 输出他人内容"是否属于 AC-02 的验收范围 | 02【待确认 34】、04 Q15 | 只作加固用例记录，**不作 AC-02 的判定依据**；前三类越权（跨工作区搜索、访问他人文档、打开他人旧引用）照常判定 |
| 2 | 删除文档后，**检索层面**是否也必须不可命中 | 01 **Q5** | 目前只承担 US-A 的"旧链接取不回"；"检索不可命中"未写成 P0 硬验收 |
| 3 | 用户被撤权后，**历史对话里已生成的回答**是否还可见 | 01 **Q6** | PRD 只写"旧链接"，未提历史消息；暂不表态 |
| 4 | **原始文件**保留到什么时候 | 01 **Q15** | 已定：文档存续期间必须能打开原文（US-A 要求）；**长期保留、保留期限、删除机制、删除权限仍待确认** |

### 3.2 01-需求复盘 未决问题

**Q1～Q16**（共 16 条）。与 P0 验收关系最大的几条：

- **Q2** FR-003 的"批量基础操作"具体指什么（02 的 STORY-26 整条挂在这里）
- **Q4** "来源定位"精确到页码 / 章节 / 段落 / 字符区间
- **Q10** "离线回归"跑什么、怎么判（04 的 T43 已给最小用例集，技术形态待定）
- **Q11** 引用准确率 95%、拒答 90% 的评测集谁准备、口径谁定
- **Q16** 两份资料说法不一致时，P0 问答怎么呈现（03 的 C21、02【待确认 37】、04 Q5 同一问题）

### 3.3 03-系统架构 未关闭项

**C1～C5、C7～C13、C15、C16、C18～C21**（C6、C17 已关闭；C14 已收窄为"域名白名单与限速参数"）。

其中会影响 P0 验收的三条：

- **C9** 引用二次鉴权由模块三执行，还是由 2A 再判一次
- **C11** 无权限时返回"无权限"还是"不存在"
- **C12** "来源位置"精确到什么程度（与 01 Q4 是同一问题）

### 3.4 04-任务分解 未决问题

**Q1～Q21**（共 21 条，与 01 的 Q 编号不是同一套，引用时要写清出处）。会卡住开工的 7 条见 04 §6.1。

---

## 4. 文档约定

- **标签五类**：【PRD 明确】/【讲义补充】/【我的理解】/【我的建议】/【待确认】——故意不标"已定"，未确认的不会被写成要求。
- **编号**：01 用 Q1～Q16；02 用 STORY-01～26 和【待确认 1～38】；03 用 C1～C21；04 用 Q1～Q21 和任务卡 T01～T47。
- **术语**：工作区、知识库、文档、片段（Chunk）、引用（Citation）五级，定义见 03 §3.7。
- **修改留痕**：每份文档末尾都有修订记录，说明改了什么、为什么改。
- **换行符**：01、02 用 CRLF；03～06 与本 README 用 LF。

---

## 5. 环境

**准备 Python 环境**（首次执行；需要 uv：https://docs.astral.sh/uv/）

```bash
cp .env.example .env          # Windows PowerShell: copy .env.example .env
uv sync                       # 按 uv.lock 装依赖，自动使用 Python 3.13
```

> 没有 uv 时可用 `python -m venv .venv` + `pip install -r requirements.txt` 作为备用方案。

**端口**：5433（宿主机）→ 5432（容器内）

**连接串**（`.env` 中的 `DATABASE_URL`）：

```
postgresql://postgres:pyknora123@localhost:5433/pyknora
```

**令牌签名密钥**（`.env` 中的 `AUTH_SECRET`）：`AUTH_SECRET` 不设置会退回代码内的开发默认密钥，仅限本地调试；该默认值公开在仓库里，任何人都能用它伪造令牌。生成方法见 `.env.example`。

> **2026-12-03 安全说明**：曾有一个开发用 `AUTH_SECRET` 进入公开历史（已从当前 `.env.example` 移除），已完成全员轮换。**旧值视为泄露，任何环境不得再使用**；本地 `.env` 请使用新生成的值。

> `.env` 由 `app/config.py` 在启动时自动加载（只补充、不覆盖已有环境变量），不需要额外的 `--env-file` 参数。

**启动基础设施**（Docker Compose：PostgreSQL 复用已有卷 `pyknora_pgdata`，Day04 新增 Redis 作 Celery broker）：

```bash
docker compose up -d                      # db + redis
docker compose ps                         # 两个都应是 healthy
```

**应用迁移**（`migrations/` 按编号顺序执行，均可重复执行）：

```bash
docker exec -i pyknora-db psql -U postgres -d pyknora < migrations/001_init.sql
docker exec -i pyknora-db psql -U postgres -d pyknora < migrations/002_add_failure_reason.sql
docker exec -i pyknora-db psql -U postgres -d pyknora < migrations/003_day03_chat.sql
docker exec -i pyknora-db psql -U postgres -d pyknora < migrations/004_day03_trgm.sql
docker exec -i pyknora-db psql -U postgres -d pyknora < migrations/005_ingestion_jobs.sql
docker exec -i pyknora-db psql -U postgres -d pyknora < migrations/007_auth_members.sql
docker exec -i pyknora-db psql -U postgres -d pyknora < migrations/008_chunk_embeddings.sql
```

> 007 给账号登录加字段，008 给片段加向量列（需要镜像自带的 pgvector 0.8.7）。
> 存量片段的向量用 `scripts/backfill_embeddings.py` 回填，详见 `docs/Day05/00-Day02遗留补齐契约.md` §4。

**验证数据库**（Python 脚本，确认 Day02–Day04 共 14 张表 + `failure_reason` 列 + `pg_trgm` 扩展齐全）：

```bash
uv run python scripts/check_db.py
# 校验隔离库时用环境变量指定连接串，不改 .env：
# DATABASE_URL=postgresql://postgres:pyknora123@localhost:5433/pyknora_test uv run python scripts/check_db.py
```

**验证**（psql 命令行，直接查看表清单）：

```bash
docker exec -it pyknora-db psql -U postgres -d pyknora -c "\dt"
```

**跑测试**：

```bash
uv run pytest -q              # dev 当前期望 533 passed, 1 skipped
```

> 那 1 条 skipped 是 `tests/test_ingestion.py::test_real_worker_end_to_end`：
> 它要起真实 Celery worker，需要 Redis，受 `TEST_REDIS=1` 门控。本机没设就跳过（正常）；
> CI 里设了 `TEST_REDIS=1` 且带 redis 服务容器，所以每次都真跑。
> 本机想真跑：`docker compose up -d redis`，再设 `TEST_REDIS=1` 和 `REDIS_URL`。

> 旧的 2 条 xfail（代次切换/回滚的 HTTP 入口）已随契约 v0.4 关闭，当前 **0 xfailed**。
> 跑 lint / 覆盖率前先装 CI 工具：`uv sync --group ci`。

**启动服务**（两个进程，各开一个终端）：

```bash
# 终端 1：API
uv run uvicorn app.main:app --port 8000
# 浏览器或 curl 访问 http://127.0.0.1:8000/health  → {"status":"ok"}（纯存活探针）
#                      http://127.0.0.1:8000/healthz → {"status":"ok","database":"ok"}（含数据库就绪）

# 终端 2：Celery worker（Windows 必须 --pool=solo，默认的 prefork 池依赖 fork）
uv run celery -A app.ingestion worker --pool=solo --loglevel=info
```

> **不启动 worker 也能上传**：此时 API 需以 `CELERY_TASK_ALWAYS_EAGER=1` 启动，
> 任务在投递处同步执行完，不需要 Redis。这是课堂降级方案，前端要如实标注"同步模式"。
>
> API 与 worker 必须看到同一个原文目录。默认都是仓库下的 `storage/`；
> 若用 `DOCUMENT_STORAGE_ROOT` 改过，两边要设成同一个值。

---

### 5.1 打开前端页面

前端是原生静态页，位于 `frontend/`：

```text
frontend/index.html      页面结构
frontend/styles.css      样式
frontend/app.js          KB/文档/上传/jobs/SSE/引用/取消
frontend/design-preview.html  纯设计稿（不接后端）
```

页面结构、状态机、SSE 字段、截图与异机复现详见 `docs/Day04/03-Web页面与用户流程.md`。

#### 静态托管（由成员五在 app/main.py 中合入）

前端与 API **同源**，不启用 CORS。FastAPI 需要两条路由：

```python
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

app.mount("/static", StaticFiles(directory="frontend"), name="static")


@app.get("/")
def index():
    return FileResponse("frontend/index.html")
```

- `GET /` → `frontend/index.html`
- `/static/styles.css`、`/static/app.js` → `frontend/` 下的同名文件
- 前端只写相对路径，不写死 `http://localhost:8000`
- **成员二不改 `app/main.py`**，托管由成员五统一合入（契约 §6）

#### 灌入演示数据

使用自己的隔离库，不要把演示数据灌进共享库：

```bash
CELERY_TASK_ALWAYS_EAGER=1 uv run python scripts/seed_eval.py --force
```

> `--force` 会重建 `eval/` 的评测文档；seed 后用户与工作区 ID 见 `eval/seed_state.json`。

#### 生成访问令牌

优先使用成员五提供的脚本：

```bash
uv run python scripts/issue_dev_token.py <user_id>
```

脚本尚未合入时，临时用：

```bash
uv run python -c "from app.auth.identity import issue_token; print(issue_token('<user_id>'))"
```

`user_id` 取 `eval/seed_state.json` 的 `ws_a.user_id` 或 `ws_b.user_id`。令牌有效期 1 小时，只存 `sessionStorage`。

#### 打开页面

浏览器访问：

```text
http://127.0.0.1:8000/?wid=<workspace_id>
```

`wid` 会预填到登录框。两种进入方式：

- **账号登录（默认）**：邮箱 + 密码。首次点「注册」建账号，再新建或选择工作区；admin 可在左下角「成员管理」里按邮箱邀请成员、调整角色。
- **令牌（开发者入口）**：粘贴上面脚本签发的令牌并手填工作区 ID，用于没有账号的夹具用户与评测种子用户。

两者拿到的是同一种令牌，后端鉴权完全一致。上传支持 PDF / DOCX / TXT / MD / HTML（单文件 10 MB）。接口与口径见 `docs/Day05/00-Day02遗留补齐契约.md`。

> 如果打开是 404 或没有样式，先确认 `app/main.py` 已按上面的映射挂载了 `/` 与 `/static`。

**关停**：

```bash
docker compose down           # 停止数据库容器（数据卷保留）
```

**重置数据**（清空全部业务数据，保留表结构；⚠️ 破坏性操作）：

```bash
docker exec -i pyknora-db psql -U postgres -d pyknora < scripts/reset_db.sql
```

> **共享库使用约定**：本组当前共用同一套数据库。执行重置前必须在组内确认"此刻没有人在跑测试或演示"，
> 否则会清掉别人正在用的数据。各自开发时建议优先使用**本地库**（自己的 `docker compose up -d`），
> 只在联调时连共享库。

---

## 6. 当前状态

**Day 2 已完成收口（2026-12-02，集成分支 `dev`）**

| 项 | 状态 |
|---|---|
| 数据库 | 9 张表（`001_init.sql`）+ `002_add_failure_reason.sql`；迁移可重复执行 |
| 成员一 · 身份与权限 | ✅ 签名令牌（HMAC-SHA256 + 有效期）、`require()` 三角色判定、401/403/404 分档 |
| 成员二 · 知识库与文档 | ✅ 知识库 CRUD、导入、版本链（v1/v2、同内容 unchanged）、B4 四步删除、引用取原文 |
| 成员三 · 文档处理与索引 | ✅ 解析/切分/增量判定/片段写入；代次 G1/G2 构建、四项校验、原子切换、回滚（数据层） |
| 成员四 · 检索与引用 | ✅ 授权检索（先限定范围再查）、来源位置、引用二次鉴权 |
| 成员五 · 骨架与集成 | ✅ 契约 v0.3、测试夹具、AUTH-01～12、E2E 九步、CI、最终集成 |
| 测试 | **406 passed, 0 skipped, 0 xfailed**（Day02 收口）；当前 `dev` 为 **505 passed**（含 Day03 全部改动） |
| CI | GitHub Actions：`lint`（ruff format/check）、`test`（真实 PG + 迁移幂等 + pytest）、`gitleaks`；任何分支 push 都触发 |
| 分支模型 | `master` = 稳定/交付分支（不接日常改动）；`dev` = 日常开发集成分支（所有人从这里开分支、PR 回这里）；`archive` = 历史制作记录（原 main，冻结） |

**分支约定**：

- 开工前先 `git pull origin dev`，从 `dev` 开自己的分支，PR 目标也是 `dev`
- `master` 只接收 `dev` 的整体合并（里程碑/交付时），任何人不得直接推
- `archive` 冻结，只作历史记录，不再接收提交
- `dev` 的保护要求：PR + `lint` / `test` / `gitleaks` + 分支必须是最新

**Day 2 交付文档**（`docs/Day02/`）：`00-波次0契约对齐.md`（v0.3 已签字）、`01-数据流图.md`（定稿）、
`02-文档与索引版本记录.md`、`03-身份权限矩阵.md`、`04-越权测试报告.md`（汇总）、`05-技术设计与决策.md`（汇总）、
`06-AI协作记录.md`（五人均已填）、`07-未完成与风险清单.md`、两份交接单（08-2A / 08-2B）、
每人一份 `个人/成员X-数据流分析.md`。

**Day2 时没做（留到 Day3+，详见 07）**：KB 详情（G1）、文档详情（G5）、任务历史表（S4）、
正文存储决策（S7）、向量检索与 embedding（N4）、三格式上传入口（N5）、前端（N6）、
工作区/成员管理接口（N1）；services 层的 SQL 下沉（N2 债务）。
- 技术选型（Vue / FastAPI / PostgreSQL / pgvector / Docker）**全部是初步建议**，状态见 05，未升级为结论。

**Day 3 已完成收口（2026-12-03，集成分支 `dev`）**

| 项 | 状态 |
|---|---|
| 数据库 | 13 张表（新增 `003`：conversations/messages/message_citations/agent_runs；`004`：pg_trgm）；迁移两遍幂等实测通过 |
| 成员一 · 权限与拒答安全 | ✅ deny/abstain/注入/停止条件/引用二次授权 23 条安全用例（`07` 报告）；SAFE-03/09 未实现已如实登记 |
| 成员二 · 评测集与失败台账 | ✅ 45 题口径文档（`02`）、失败样本复测台账（`05`），数据源统一到 `65c2308` 同批次 |
| 成员三 · 基线检索与优化 | ✅ `score`+`mode`（keyword/trgm/fusion）、基线与候选评测、选型报告（`01`/`03`/`04`） |
| 成员四 · 证据门控与引用 | ✅ 五类门控规则、`[E1]..[En]` 编号、落库前 8 类剔除、读取端点版本+`quote_hash` 复核（G-3 关闭） |
| 成员五 · 框架与集成 | ✅ 会话/运行接口、stub 网关、评测框架、CI、G4 重试、最终集成与硬门槛自查 |
| 检索优化结果 | keyword Recall@5 **0.0000** → trgm **0.7714** → fusion **0.9143**；另有 keyword_terms **0.8571**（12-04 追加，不依赖 pg_trgm）；deny 5/5；hit 级退化 0 条 |
| 测试 | **505 passed, 0 skipped, 0 xfailed** |

**Day 3 交付文档**（`docs/Day03/`）：`00-开工约定.md`、`00-硬门槛自查.md`、`01-优化选型.md`、
`02-固定评测集与口径.md`、`03-基线评测报告.md`、`04-优化前后对比.md`、`05-失败样本记录.md`、
`06-可信证据与引用设计.md`、`07-拒答停止与安全测试.md`、`08-AI协作与问题清单.md`、
`08-成员四-证据与引用交接单.md`、`Day03-执行计划.md`。

**Day3 已知缺口（如实登记，详见 `08` §8）**：语义充分性判别器（SAFE-03）、超时/次数预算（SAFE-09）、
历史消息撤权复查（SAFE-07）、SSE 流式、跨进程取消、完整向量检索。

**评测复跑**（前置：库内评测片段数 = 225）：

```bash
uv run python eval/run_eval.py run --mode keyword --out /tmp/baseline_keyword.json
uv run python eval/run_eval.py run --mode trgm    --out /tmp/candidate_trgm.json
uv run python eval/run_eval.py run --mode fusion  --out /tmp/candidate_fusion.json
uv run python eval/run_eval.py run --mode keyword_terms --out /tmp/candidate_keyword_terms.json   # 2026-12-04 追加：Recall@5 0.8571
```
