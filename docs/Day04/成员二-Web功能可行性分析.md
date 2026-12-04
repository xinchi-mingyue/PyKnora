# 成员二 Web 功能可行性分析

> 分析对象：Day04 执行计划 v0.2（2026-12-04 修订版）与成员二任务卡 M2-1～M2-5
> 分析基准：本仓库 `day03-hyh` 分支 HEAD `407baa7`（2026-12-04 15:20 项目更新后）
> 分析日期：2026-12-04
> **复核更新（2026-12-04 15:36，SSE 已合入）**：契约 v1.5 的四处缺口已定；v1.8 订正了 `app/main.py` 归属（成员二不碰）。代码侧 `005`、jobs API、Celery、上传 `job_id`、SSE/取消均已进 `dev`；仍缺前端正式文件、令牌脚本与静态托管。最新结论见 §0。

---

## 0. v1.8 复核结论（最新）

| 原缺口 | 契约处理 | 状态 |
|---|---|---|
| 没有登录 / 令牌签发 | “登录”= 粘贴预签发令牌；`scripts/issue_dev_token.py` 生成 1 小时令牌；不做 HTTP 签发接口 | ✅ 已定 |
| 没有工作区接口 | `workspace_id` 输入框 + `?wid=` 预填；下拉选择登记为降级项 | ✅ 已定 |
| 上传响应缺 `job_id` | 202 响应新增 `job_id`；对外状态 `pending/ready/failed`；`job_id=null` 表示同内容重复上传 | ✅ 已定 + 代码已合入 |
| `citation_id` 口径 | 点击引用用 `chunk_id`，`citation_id` 仅审计 | ✅ 已定 |

**契约 v1.8 新增、与成员二直接相关的约束**：

| 项 | 内容 |
|---|---|
| 错误格式 | 错误码一律小写下划线；错误体 `{code, message, request_id}`；正常 2xx 只在响应头带 `X-Request-ID` |
| 健康检查 | 新增 `GET /healthz`（含数据库就绪），`/health` 行为不变 |
| SSE 终态 | `run_completed` 带 `message_id`；`usage.provider` 标明 stub/openai；终态恰好一次且是最后一个事件 |
| jobs retry | 授权用 `document:write`；活跃任务幂等返回 200 不重投；跨工作区 404 |
| 文件归属 | **v1.8 已订正**：`app/main.py` 只有成员一（M1-1）与成员五（托管前端）改；**成员二只交 `frontend/`，不碰 main.py** |

**当前实现状态**：

- ✅ **M2-1 页面文件可以立即写**：现有 KB / 文档接口 + 预签发令牌即可跑通“建库 → 上传 → 文档列表”。
- ✅ **M2-4 后端已落地**（`dev` `407baa7`）：`migrations/005_ingestion_jobs.sql`、`app/api/jobs.py`、`app/services/ingestion_service.py`、`app/ingestion.py`、`app/repositories/jobs.py`；上传响应已带 `job_id`；Compose 已加 Redis。
- ✅ **M2-2 / M2-3 后端已落地**（`dev` `e4f2b3b`，成员四 PR #14）：`MessageCreate.stream`、`stream_events()`、`iter_tokens()`、`StreamingResponse`、六种事件、取消终态；`tests/test_chat_sse.py` 已合入。
- ✅ **正式前端初版已完成**：`frontend/index.html`、`styles.css`、`app.js` 已接真实 KB/文档/jobs/SSE/引用接口；用临时同源挂载 + eval seed 跑通登录、上传、问答、引用。
- ⏳ **浏览器同源托管**：`app/main.py` 还没有 `StaticFiles`，等成员五把 `/static/*` 与 `/` 接上；当前只能用临时预览服务验证。
- ⏳ **令牌脚本**：契约 D2 的 `scripts/issue_dev_token.py` 仍不存在于 `dev`；临时可用 `issue_token()` 一行命令。
- ✅ **本地环境已起**：`pyknora-db` + `pyknora-redis` 运行中；`pyknora-hyh` 已应用 005，`check_db.py` 确认 14 张表齐全；eval seed 已灌入。
- ⚠️ **契约文件头仍是 v1.7**：提交信息写的是 v1.8，内容已包含 `app/main.py` 归属订正，只是版本号没同步，不影响实现。

> 以下 §1～§9 为 2026-12-04 上午基于 v0.2 的原始分析，保留作决策记录；与 §0 冲突时以 §0 为准。

---

## 1. 初版结论（历史）

| 场景 | 能否完成 |
|---|---|
| 接受“粘贴预签发令牌 + 固定/手填 workspace_id”，并补上 `job_id` | ✅ 可以完成，能演示建库 → 上传 → 问答 → 引用 → 取消 |
| 要求真正的账号登录、工作区下拉选择 | ❌ 按当前计划做不出来，没有人负责这两个接口 |
| 不补上传响应的 `job_id` | ❌ M2-4 一定卡住，`processing → ready` 无法实现 |

v0.2 计划修的是迁移编号、启动命令、Celery 文件位置、Compose 改造等工程口径，**没有补成员二依赖的三个接口缺口**。

---

## 2. 更新版计划核对

### 2.1 v0.2 已经修好的部分

| 项 | 内容 |
|---|---|
| 迁移编号 | 异步入库迁移从 004 改为 **005**，避免与 Day03 的 `004_day03_trgm.sql` 冲突 |
| Celery 定位 | 统一到 `app/ingestion.py`，与 `celery -A app.ingestion` 对应 |
| 启动命令 | 改成真实 psql 迁移 + `uv run`，去掉参考仓库的 `pyknora-migrate` / `--locked` |
| Compose | 从“新建”改为改造现有 `docker-compose.yml`，保留 postgres 与 `pyknora_pgdata` 卷 |
| 检索口径 | 明确四模式（`keyword` / `keyword_terms` / `trgm` / `fusion`），继续不做 embedding |
| 身份口径 | 明确沿用 HMAC 令牌，不引入 JWT / sessions 表 |
| SSE 顺序 | 明确“门控先于流式”，abstained 是终态之一 |

### 2.2 v0.2 仍然没修的部分

| 缺口 | 影响 |
|---|---|
| 没有登录 / 令牌签发接口 | M2-1 的“登录”无法按字面完成 |
| 没有 `GET /workspaces` / `GET /me` | M2-1 的“显示当前工作区”只能硬编码或手填 |
| 上传响应是否返回 `job_id` 未定义 | M2-4 无法轮询 `GET /jobs/{job_id}` |
| `citation_id` 与 `GET /citations/{cid}` 的口径未钉死 | M2-3 点击引用可能 404 |
| 计划写 `documents.status`，但表中没有该列 | 成员五可能加错列，与现有列表口径分叉 |

---

## 3. 成员二任务卡逐项判断

### M2-1 静态页骨架：登录、工作区、KB 列表、上传、文档状态

**判断：⚠️ 大部分可以做，两项卡住。**

现在已具备：

- `GET /workspaces/{wid}/knowledge-bases`：知识库列表
- `POST /workspaces/{wid}/knowledge-bases`：新建知识库
- `POST /workspaces/{wid}/knowledge-bases/{kid}/documents`：上传 `.txt` / `.md`（JSON 文本，不是 multipart）
- `GET /workspaces/{wid}/knowledge-bases/{kid}/documents`：文档列表与最新状态

卡住的部分：

1. **登录**：后端只有 `get_principal()` 验令牌，没有登录或签发令牌的 HTTP 接口。`issue_token()` 只能在 Python 里调用。
2. **当前工作区 / 身份**：`app/api/workspaces.py` 仍是占位文件，没有 `GET /workspaces`、`GET /me` 或成员关系接口。
3. **静态托管**：`app/main.py` 没有 `StaticFiles` 挂载，需要成员二加，改完告知成员五。

可行降级：

- 页面上提供“令牌”和“workspace_id”两个输入框，令牌由 Python 预生成；
- 页面显示用户的 `user_id`（可从令牌 payload 读）和手填的工作区 ID，而不是从服务端查工作区名。

### M2-2 问答区接入 SSE：逐字显示

**判断：❌ 当前做不了，等成员四。**

现状：

- `app/api/conversations.py` 的 `MessageCreate` 只有 `content`，没有 `stream`；
- `app/services/chat.py` 的 `answer()` 是同步函数，返回完整 JSON；
- `app/services/chat_gateway.py` 的 `chat` 只有同步 `generate()`，没有 token 级生成器；
- 没有 `StreamingResponse`、没有 SSE 事件序列化。

等成员四交付 M4-1/M4-2 后，前端按计划的事件协议接入即可：

- `run_started`
- `token`
- `citation`
- `run_completed`
- `run_failed`
- `run_cancelled`

### M2-3 引用按钮 + 取消按钮 + 前端状态机

**判断：✅ 基本可以做，但引用 ID 口径要统一。**

可以做：

- 同步响应里有 `message.citations`，包含 `chunk_id`；
- `GET /citations/{cid}` 已存在，会做二次鉴权、版本与 `quote_hash` 复核；
- `GET /agent-runs/{run_id}` 与 `POST /agent-runs/{run_id}/cancel` 已存在。

做不了 / 需注意：

- **取消**：同步 stub 瞬间完成，用户点取消时运行已结束；要等 SSE 生成循环和 `run_cancelled` 终态。
- **引用 ID**：现有 `GET /citations/{cid}` 的 `cid` 实际是 `chunk_id`（`indexed_chunks.id`），不是 `message_citations.id`。SSE 的 `citation` 事件同时带 `citation_id` 与 `chunk_id`，前端如果拿 `citation_id` 拼 URL 会 404。建议明确：**点击引用使用 `chunk_id`**。

### M2-4 文档上传后轮询 `/jobs/{id}` 显示 processing → ready

**判断：❌ 当前做不了；全员完成后可以，但缺 `job_id`。**

现状：

- 没有 `ingestion_jobs` 表；
- 没有 `migrations/005_ingestion_jobs.sql`；
- 没有 `app/api/jobs.py`、`app/services/ingestion.py`、`app/repositories/jobs.py`；
- 上传是同步切片，写完片段直接回写 `ready`，不存在 `processing`。

全员完成后：

- 成员五会交迁移 005、`GET /jobs/{job_id}`、`POST /jobs/{job_id}/retry`、Celery worker；
- 但计划没有定义**上传响应如何返回 `job_id`**。前端只有 `document_id` / `version_id`，无法轮询。

必须在 M5-1 验收里补：

```json
{
  "document_id": "...",
  "version_id": "...",
  "job_id": "...",
  "status": "processing"
}
```

### M2-5 演示脚本与页面截图、异机复现说明

**判断：⚠️ 可先写同步版；异机复现依赖登录方案和种子数据。**

需要写清：

- 怎么启动 API、worker、postgres/redis；
- 怎么生成令牌（Python 命令）；
- 怎么 seed 用户、工作区、知识库（`uv run python eval/run_eval.py seed`）；
- 前端同源托管地址；
- 当前已知缺口（无真登录、无 processing 等）。

---

## 4. 三个必须补的契约点

### 4.1 登录 / 令牌签发

计划只让成员一“复核 HMAC 令牌”，没有让任何人“签发令牌”。

两种处理方式：

| 方式 | 结论 |
|---|---|
| **A. 接受粘贴预签发令牌** | M2-1 可以过；M2-5 写清生成命令即可 |
| **B. 要求账号密码 / 页面登录** | 必须给成员一加卡，例如 `POST /auth/dev-token`（仅开发环境），并明确生产禁用 |

不建议把 `AUTH_SECRET` 暴露到前端让浏览器自己签令牌。

### 4.2 当前工作区 / 身份

最小补充：

- `GET /workspaces`：返回当前用户可访问的工作区列表（`id`、`name`、`role`）；
- 或 `GET /me`：返回 `user_id`、`workspace_id`、`role`。

没有这两个接口，前端只能：

- 硬编码 eval seed 里的固定 UUID；
- 或让用户手填 workspace_id。

### 4.3 上传响应必须返回 `job_id`

M2-4 的轮询链路是：

```text
上传 → 得到 job_id → GET /jobs/{job_id} → processing → ready / failed
```

如果上传只返回 `document_id`，现有 jobs 接口没有“按 document 查 job”的入口，前端无法继续。

---

## 5. 两个二级问题

### 5.1 `citation_id` 不是引用打开 ID

`message_citations` 表有独立的 `id`，但 `GET /citations/{cid}` 的 `cid` 是 `chunk_id`。

- SSE `citation` 事件：同时带 `citation_id` 和 `chunk_id`；
- 前端点击：应使用 `chunk_id`；
- 建议在 M4-3 文档和测试里写死，避免 404。

### 5.2 `documents.status` 并不存在

计划写“worker 更新 `documents.status`（processing/ready/failed）”，但现有 `documents` 表只有：

- `id`
- `workspace_id`
- `kb_id`
- `logical_name`
- `current_version_id`
- `deleted_at`
- `created_at`

用户可见状态实际在 `document_versions.parse_status`，列表接口把 `processing` 映射回 `pending`。

建议统一写成：

> worker 更新 `document_versions.parse_status`；`GET /jobs/{job_id}` 返回 job 状态；文档列表继续从 `document_versions` 取最新状态。

---

## 6. 全员完成后的验收判断

| 验收项 | 结果 | 前置条件 |
|---|---|---|
| 浏览器打开页面 | ✅ | 成员二加 `StaticFiles` |
| 登录 | ⚠️ 降级 | 粘贴预签发令牌；否则需成员一补接口 |
| 显示当前工作区 | ⚠️ 降级 | 手填/固定 workspace_id；否则需成员一补接口 |
| 知识库列表/新建 | ✅ | 现有接口 |
| 上传 `.md` / `.txt` | ✅ | 现有接口；文件选择后用 `FileReader` 读文本 |
| processing → ready | ✅ | 成员五交 005 + jobs + Celery，且上传响应返回 `job_id` |
| 逐字显示 | ✅ | 成员四交 SSE |
| 引用点击 | ✅ | 使用 `chunk_id` 拼 `GET /citations/{cid}` |
| 取消并查状态 | ✅ | 成员四交 SSE 取消 + 终态 |
| 异机复现 | ⚠️ | 需要写清令牌生成、seed、启动顺序 |

---

## 7. 建议的最小计划修订

只加三行，不扩大范围：

1. **成员一**：新增 `POST /auth/dev-token`（仅开发环境）或明确“演示使用预签发令牌”；新增 `GET /workspaces`（当前用户可访问工作区）。
2. **成员五 M5-1**：上传响应增加 `job_id`；`GET /jobs/{job_id}` 返回 `status`、`error_code`、`error_message`、`document_id`、`updated_at`；重试权限映射到现有 `document:write`，不要发明新动作名。
3. **成员四 M4-3**：明确 SSE `citation` 事件中 `chunk_id` 才是 `GET /citations/{cid}` 的入参；`citation_id` 仅作审计标识。

---

## 8. 当前仓库事实依据

| 事实 | 位置 |
|---|---|
| 没有前端目录 | `frontend/` 不存在 |
| 没有静态托管 | `app/main.py` 只有 `/health`，无 `StaticFiles` |
| 没有 SSE | `app/api/conversations.py` 的 `MessageCreate` 无 `stream`；`app/services/chat.py` 同步 |
| 没有 jobs / Celery | `app/api/jobs.py`、`app/services/ingestion.py`、`app/repositories/jobs.py` 均不存在 |
| 没有迁移 005 | `migrations/` 只有 001～004 |
| 没有登录接口 | `app/auth/identity.py` 只有 `issue_token()` Python 函数 |
| 没有工作区接口 | `app/api/workspaces.py` 为占位文件 |
| 引用 ID 口径 | `app/api/citations.py` 的 `cid` = `chunk_id`；`message_citations` 另有 `id` |
| 文档状态字段 | `documents` 表无 `status`；状态在 `document_versions.parse_status` |
| 创建会话真实路径 | `POST /workspaces/{wid}/conversations`，不是 `POST /conversations` |

---

## 9. 结论

- **成员二的功能主体可以实现**：页面骨架、KB 管理、上传、同步问答、引用、SSE 接入、jobs 轮询、取消，都有对应负责人和接口。
- **但“登录”和“工作区选择”没有负责人**，按当前计划只能降级为“粘贴令牌 + 手填 workspace_id”。
- **M2-4 还缺 `job_id` 契约**，不补就一定卡住。
- 补上第 7 节的三行修订后，成员二可以按 Day04 验收口径完整交付；不补则应在 `09-遗留问题与Day5交接.md` 如实登记“登录/工作区选择为降级实现，processing 状态依赖 jobs 契约”。
