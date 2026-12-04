# 成员二 · Web 页面与用户流程

> 状态：初版已完成；登录、KB/文档、上传/jobs、SSE、引用已用真实后端联调
> 实现文件：`frontend/index.html`、`frontend/styles.css`、`frontend/app.js`
> 设计预览：`frontend/design-preview.html`（纯静态稿，便于看布局）
> 依据：`docs/Day04/00-波次0契约对齐.md` v1.8（文件头仍写 v1.7）、`docs/Day04/4-成员二-Web页面与流程(1).md`
> 更新日期：2026-12-04

---

## 1. 设计目标

把 Day04 必须打通的流程做成一个**单页、同源、零构建**的 Web 界面：

```
粘贴令牌 → 填入 workspace_id → 选/建知识库 → 上传文档
→ 轮询 job 状态（处理中 → 就绪 / 失败）
→ 提问（SSE 逐字显示）→ 点击引用看原文 → 取消并查状态
```

不做：复杂 UI、路由、组件库、React/Vite、账号密码登录、工作区下拉。

---

## 2. 信息架构

```text
PyKnora
├── 登录层（Mock 身份）
│   ├── 访问令牌输入
│   ├── workspace_id 输入（支持 ?wid= 预填）
│   └── 令牌生成说明
└── 主界面
    ├── 顶栏：品牌 / 当前工作区 / 连接状态 / 身份 / 退出
    ├── 左侧栏：知识库列表、新建知识库、当前连接信息
    └── 主区域
        ├── 文档管理
        │   ├── 上传卡片（.md / .txt）
        │   ├── 概览：文档总数 / 处理中 / 失败
        │   └── 文档表格：名称、版本、状态、时间、操作
        └── 知识问答
            ├── 消息区（用户 / 助手 / 流式状态 / 引用 chip）
            ├── 输入区（Enter 发送、Shift+Enter 换行、取消）
            └── 引用原文面板（chunk_id、位置、原文、二次授权说明）
```

---

## 3. 布局

### 3.1 主界面（桌面端）

```text
┌──────────────────────────────────────────────────────────────────────┐
│ P PyKnora   [研发规范库 ws_a] [已连接]      [A user-a] [退出]        │
├──────────────┬───────────────────────────────────────────────────────┤
│ 知识库    +  │ 研发规范库 / 文档管理                  [刷新] [+ 新建] │
│              │ 文档管理                                              │
│ ● 员工手册12 │ [文档管理 12] [知识问答]                              │
│ ○ 差旅报销 6 │ ┌───────────────────────────────────────────────────┐ │
│ ○ 财务制度 4 │ │ 上传文档：.md/.txt，≤1MB       [选择文件][开始上传]│ │
│ + 新建知识库 │ └───────────────────────────────────────────────────┘ │
│              │ [文档总数 12] [处理中 1] [需要处理 1]                 │
│              │ ┌───────────────────────────────────────────────────┐ │
│              │ │ 全部文档                    [搜索] [状态筛选]     │ │
│              │ │ 文档        版本  状态      更新时间      操作    │ │
│              │ │ 员工手册v2  v2    ●已就绪   10:20        查看     │ │
│              │ │ 差旅报销    v1    ◐处理中   10:21        查看任务 │ │
│              │ │ 财务制度    v1    ●失败     10:18        详情/重试│ │
│              │ └───────────────────────────────────────────────────┘ │
│ 当前连接     │                                                       │
│ 工作区 …0001 │                                                       │
│ 令牌 59m     │                                                       │
└──────────────┴───────────────────────────────────────────────────────┘
```

### 3.2 问答视图

```text
┌──────────────────────────────────────────────┬──────────────────────┐
│ 知识问答                        [新会话]     │ 引用原文        [×]  │
│ 仅在「员工手册」范围内检索                    │ 员工手册v2.md         │
│                                              │ 第 3 章 · 薪酬       │
│                    员工每月几号发薪？ ──────▶ │ chunk_8f2a…          │
│ ◀── AI  根据 [E1]：公司付薪日期为每月 15 日。 │ ┌──────────────────┐ │
│         [E1 员工手册v2.md]                    │ │ 公司付薪日期为   │ │
│         已完成 · stub · 1.2s                 │ │ 每月 15 日。     │ │
│                                              │ └──────────────────┘ │
│                    一线城市住宿上限是多少？ ─▶ │ 已重新校验权限与版本 │
│ ◀── AI  根据 [E1]，普通员工在一线城市…▌       │ [打开原文]           │
│         ◐ 正在生成  [取消]                   │                      │
│ ┌──────────────────────────────────────────┐ │                      │
│ │ 问点什么…                  [取消] [发送] │ │                      │
│ └──────────────────────────────────────────┘ │                      │
└──────────────────────────────────────────────┴──────────────────────┘
```

### 3.3 登录层

居中卡片，不占主界面：

- 标题：进入工作区；
- 令牌 textarea（等宽字体，占位 `user_id.expire_at.signature`）；
- workspace_id 输入，默认值取 `?wid=` 或上次 sessionStorage；
- 主按钮：进入工作区；
- 折叠说明：`uv run python scripts/issue_dev_token.py <user_id>`，令牌 1 小时有效；
- 页面明确标注“Mock 身份入口”，不伪装成账号登录。

---

## 4. 组件与状态

### 4.1 状态徽章

| 状态 | 展示 | 颜色 |
|---|---|---|
| `ready` | 已就绪 | 绿色 |
| `pending` / `queued` / `running` | 处理中（带 spinner） | 琥珀色 |
| `failed` | 失败 + `error_code` / `failure_reason` | 红色 |
| `cancelled` | 已取消 | 中性灰 |
| `abstained` | 已拒答 | 中性灰 |

> 对外状态只有 `pending / ready / failed`；`processing` 是内部值。处理中状态来自 `GET /jobs/{job_id}` 的 `queued / running`，不要轮询文档列表的 `pending`。

### 4.2 文档表格

列：文档、当前版本、状态、更新时间、操作。

- **ready**：操作“查看”；
- **queued / running**：显示 job 状态与已排队时长，操作“查看任务”；
- **failed**：显示错误原因，操作“详情 / 重试”（重试走 `POST /jobs/{job_id}/retry`，活跃任务幂等返回 200）；
- 上传响应 `job_id=null`（同内容重复上传）：直接按 `unchanged` 处理，不轮询。

### 4.3 对话状态机

```text
idle → running → completed
                → abstained
                → failed
                → cancelled
```

| 状态 | 发送按钮 | 取消按钮 | 说明 |
|---|---|---|---|
| idle | 可用 | 禁用 | 可输入 |
| running | 禁用 | 可用 | 逐字追加，显示“正在生成” |
| completed | 可用 | 禁用 | 显示 usage / provider / 引用数 |
| abstained | 可用 | 禁用 | 显示固定拒答文案 |
| failed | 可用 | 禁用 | 显示 `error.code` / `message`，不无限转圈 |
| cancelled | 可用 | 禁用 | 保留已生成文字，`GET /agent-runs/{id}` 为 cancelled |

**取消的口径（按成员四接入指引）**：

- 点击取消先 `POST /agent-runs/{run_id}/cancel`，`run_id` 必须来自 `run_started`；
- 浏览器 `abort()` 只断开连接，不算服务端取消；**不允许**超时后本地直接把状态改成 `cancelled`；
- 若 4 秒内没收到 `run_cancelled`，用 `GET /agent-runs/{run_id}` 查服务端状态；只有服务端返回 `cancelled` 才更新 UI，仍在 `running` 就提示“取消请求已发送，服务端仍在收尾”；
- 终态确认后才关闭读取连接。

**生成看门狗（防止无限“生成中”）**：

- `run_started.budget.max_duration_seconds + 10s` 作为前端等待上限；`run_started` 之前另有 60 秒首事件兜底；
- 超时后先 `GET /agent-runs/{run_id}`；服务端已终态就按终态渲染；
- 查不到终态才显示 `client_timeout`（明确是客户端等待超时），不伪装成服务端 `cancelled`；
- 失败状态附“查询服务端状态”链接，可用原 `run_id` 复查。

### 4.4 引用面板

- 触发：点击消息中的 `[E1]` 或 `E1 · 文档名` chip；
- 请求：`GET /citations/{chunk_id}`，**不是** `citation_id`；
- 展示：文档名、位置、chunk_id、原文、二次授权说明；
- 失败：404 时显示“引用不可用（可能已删除、撤权或版本已更新）”，不回显正文；
- 关闭后保留对话状态。

### 4.5 上传交互

1. `<input type=file accept=".md,.txt">`；
2. `FileReader.readAsText()` 读文本；
3. `POST /workspaces/{wid}/knowledge-bases/{kid}/documents`，body `{filename, content, source_type:"upload"}`；
4. 202 响应取 `job_id` / `status`；
5. `job_id` 非空 → 每 1–1.5 秒轮询 `GET /jobs/{job_id}`，直到 `ready` / `failed`；
6. 失败显示 `error_code`，提供重试；
7. 上传中禁用重复提交，避免同一版本重复投递。

---

## 5. 接口映射

| 动作 | 接口 | 备注 |
|---|---|---|
| 列知识库 | `GET /workspaces/{wid}/knowledge-bases` | 进入工作区后加载 |
| 新建知识库 | `POST /workspaces/{wid}/knowledge-bases` | 名称 1–100 字符 |
| 列文档 | `GET /workspaces/{wid}/knowledge-bases/{kid}/documents` | 只展示对外状态 |
| 上传 | `POST /workspaces/{wid}/knowledge-bases/{kid}/documents` | JSON 文本，202，带 `job_id` |
| 轮询任务 | `GET /jobs/{job_id}` | `queued/running/ready/failed` |
| 重试任务 | `POST /jobs/{job_id}/retry` | `document:write`，活跃任务 200 幂等 |
| 建会话 | `POST /workspaces/{wid}/conversations` | body `{kb_ids:[kid], title}` |
| 提问 | `POST /conversations/{cid}/messages` | `stream:true` + `Accept: text/event-stream` |
| 运行状态 | `GET /agent-runs/{run_id}` | 断网后查终态 |
| 取消 | `POST /agent-runs/{run_id}/cancel` | 终态后 409 |
| 打开引用 | `GET /citations/{chunk_id}` | 二次授权 + quote_hash 复核 |

所有请求带 `Authorization: Bearer <token>`；前端只写相对路径，不写死 `http://localhost:8000`。

### 5.1 SSE 实际事件（已合入 `e4f2b3b`）

请求：

```http
POST /conversations/{cid}/messages
Authorization: Bearer <token>
Content-Type: application/json
Accept: text/event-stream

{"content": "员工每月几号发薪？", "stream": true}
```

响应：

```text
id: 1
event: run_started
data: {"run_id":"...","conversation_id":"...","budget":{...}}

id: 2
event: token
data: {"text":"根据 "}
...
```

| event | data 关键字段 | 前端动作 |
|---|---|---|
| `run_started` | `run_id`、`conversation_id`、`budget` | 进入 running，保存 `run_id`，启用取消 |
| `token` | `text` | `textContent` 追加；不解析 HTML |
| `citation` | `citation_id`、`evidence_rank`、`document_id`、`chunk_id`、`kb_id`、`title` | 渲染引用 chip；点击用 **`chunk_id`** |
| `run_completed` | `run_id`、`status`（`completed`/`abstained`）、`usage`、`message_id` | 终态；显示 `usage.provider`，关闭读取 |
| `run_failed` | `run_id`、`error{code,message,retryable}`、`message_id` | 显示错误，退出 running |
| `run_cancelled` | `run_id`、`status`、`message_id` | 标记已取消，保留已生成文字 |

补充：

- 事件以空行结束，`id` 从 1 递增；前端按 `\n\n` 切帧，处理跨块 UTF-8 与多行 `data:`；
- 终态恰好一个，收到后 `AbortController.abort()` 并禁用取消；
- 同步模式仍返回 Day03 JSON；`message.citations[]` 同样用 `chunk_id`；
- `usage.provider` 为 `stub` 或 `openai`，页面可显示“stub 模式”标签。

---

## 6. 视觉规范

| 项 | 值 |
|---|---|
| 背景 | `#f5f7fb` |
| 卡片 | `#ffffff`，1px `#e4e7ec`，圆角 12px |
| 主色 | `#2563eb` |
| 文本 | `#101828` / 次要 `#667085` / 弱化 `#98a2b3` |
| 成功 | `#067647` / 背景 `#ecfdf3` |
| 处理中 | `#b54708` / 背景 `#fffaeb` |
| 失败 | `#b42318` / 背景 `#fef3f2` |
| 字体 | 系统中文字体栈 + 等宽字体展示 ID |
| 间距 | 8px 网格 |
| 动效 | 仅 spinner、光标闪烁、hover；不引入动画库 |

---

## 7. 安全与可访问性

- 令牌只存 `sessionStorage`，不写 `localStorage`，不放进 URL；
- 模型输出与引用标题一律 `textContent`，禁止 `innerHTML`；
- 401 → 清空令牌、回到登录层，并提示“令牌过期，请重新生成”；
- 403 / 404 显示统一错误，不区分“无权限”和“不存在”；
- 错误体读取 `{code, message, request_id}`，页面显示 `message`，`request_id` 放小字便于排查；
- 表单有 `label`，按钮有 `aria-label`，流式区域 `aria-live="polite"`；
- 键盘：Enter 发送、Shift+Enter 换行、Esc 关闭弹窗/引用面板。

---

## 8. 响应式

- ≥ 1120px：左侧栏 + 主区域 + 引用面板三栏；
- 900–1120px：引用面板收窄到 290px，侧栏 240px；
- < 900px：隐藏左侧栏（用顶部工作区入口替代），问答引用面板下移；
- 不做移动端深度适配，课堂演示以 1280×800 为准。

---

## 9. 待确认

| # | 项 | 影响 |
|---|---|---|
| 1 | `app/main.py` 静态托管的实际映射（`/` 与 `/static/*`） | 决定 `index.html` 引用 css/js 的路径 |
| 2 | `scripts/issue_dev_token.py` 的交付时间与输出格式 | 登录层说明按真实命令写 |
| 3 | SSE 事件是否按契约 B3 原样落地 | 决定 `app.js` 解析器字段 |
| 4 | jobs 轮询间隔与超时（建议 1s / 60s） | 避免页面无限“处理中” |
| 5 | 是否需要文档详情抽屉 | 当前文档表只有“查看”，可先不做 |

---

## 10. 下一步

1. 等成员五交付 `StaticFiles` 与 `scripts/issue_dev_token.py`；
2. 用真实 Celery worker（非 eager）验证 `queued → running → ready`，并补一个 failed job 的 UI 截图；
3. 用慢流网关复测取消，确认 `GET /agent-runs/{id}` 为 `cancelled`；
4. 补 `tests/test_web_flow.py`（静态结构 + SSE 分帧/终态兜底纯函数）；
5. 补 README 的打开页面说明、`08-AI协作记录.md` 成员二一节（本轮已做）。

---

## 11. 实现截图（本地联调）

真实后端 + `frontend/index.html`，使用 eval seed 数据，临时把 `frontend/` 挂到 `/static` 验证；截图仅作实现记录。

### 11.1 登录（Mock 身份）

![登录](screenshots/00-login.png)

### 11.2 文档管理

![文档管理](screenshots/01-documents.png)

### 11.3 知识问答（SSE 已完成）

![问答](screenshots/02-chat.png)

### 11.4 引用原文

![引用](screenshots/03-citation.png)

### 11.5 上传后任务完成

![上传](screenshots/04-upload.png)

> 截图中的“员工手册”“研发规范库”等均为 `eval/seed_state.json` 的演示数据；未使用真实企业资料。


---

## 12. 异机复现

### 12.1 前置

- Python 3.13 + `uv`；
- Docker Desktop（postgres + redis）；
- 自己的隔离库（例如 `pyknora-hyh`），**不要连共享库 `pyknora`**；
- `.env` 里填 `DATABASE_URL` 与 `AUTH_SECRET`。

### 12.2 启动与迁移

```bash
docker compose up -d
docker exec -i pyknora-db psql -U postgres -d "pyknora-hyh" -v ON_ERROR_STOP=1 < migrations/001_init.sql
docker exec -i pyknora-db psql -U postgres -d "pyknora-hyh" -v ON_ERROR_STOP=1 < migrations/002_add_failure_reason.sql
docker exec -i pyknora-db psql -U postgres -d "pyknora-hyh" -v ON_ERROR_STOP=1 < migrations/003_day03_chat.sql
docker exec -i pyknora-db psql -U postgres -d "pyknora-hyh" -v ON_ERROR_STOP=1 < migrations/004_day03_trgm.sql
docker exec -i pyknora-db psql -U postgres -d "pyknora-hyh" -v ON_ERROR_STOP=1 < migrations/005_ingestion_jobs.sql
uv run python scripts/check_db.py
```

### 12.3 灌入演示数据

```bash
CELERY_TASK_ALWAYS_EAGER=1 uv run python scripts/seed_eval.py --force
```

`--force` 会重建评测数据；不要在生产/共享库执行。seed 完成后，用户与工作区 ID 见 `eval/seed_state.json`。

### 12.4 生成令牌

优先使用成员五提供的脚本：

```bash
uv run python scripts/issue_dev_token.py <user_id>
```

脚本尚未合入时的临时替代：

```bash
uv run python -c "from app.auth.identity import issue_token; print(issue_token('<user_id>'))"
```

令牌有效期 1 小时，只放 `sessionStorage`，不写 `localStorage`。

### 12.5 同源托管（成员五负责）

`app/main.py` 由成员五改，成员二不碰。前端需要的映射：

```python
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

app.mount("/static", StaticFiles(directory="frontend"), name="static")

@app.get("/")
def index():
    return FileResponse("frontend/index.html")
```

`index.html` 已按 `/static/styles.css`、`/static/app.js` 写好。

### 12.6 打开页面

```bash
uv run uvicorn app.main:app --port 8000
```

访问：

```text
http://127.0.0.1:8000/?wid=<workspace_id>
```

页面会预填工作区 ID；粘贴令牌后进入。换机器时只要改 `DATABASE_URL` 与 `AUTH_SECRET`，前端不需要改地址（全部相对路径）。

---

## 13. 验证记录与已知缺口

### 13.1 已实际验证

- `node --check frontend/app.js` 通过；
- 真实 Edge（Playwright `channel=msedge`）+ 临时同源挂载 + eval seed：
  - 粘贴令牌后加载知识库与文档；
  - 上传 `.md` → 202 `job_id` → 轮询 → 列表显示“已就绪”；
  - 提问 → 逐字输出 `token` → `citation` → `run_completed`；
  - 回答状态：`已完成 provider=stub 49 字 1 条引用`；
  - 点击引用 → `GET /citations/{chunk_id}` → 显示 `员工手册v2.md` 原文；
  - 测试文档已删除，未留在演示库。
- 终态兜底：`run_started.budget.max_duration_seconds + 10s` 看门狗；超时先 `GET /agent-runs/{run_id}`，查不到终态才显示 `client_timeout`，不再无限“生成中”。

### 13.2 尚未验证 / 已知缺口

| 项 | 状态 |
|---|---|
| 真实慢流下点取消 | 未验证。stub 瞬时完成，点不到取消；取消逻辑已按“服务端终态为准”实现 |
| 真实 Celery worker 的 `queued/running` | 未用非 eager worker 走完整前端流程；当前只验证了 eager 的 ready |
| 失败任务的 UI（`error_code`） | 代码支持，但未用真实 failed job 截图验证 |
| 刷新页面后继续轮询进行中任务 | 未实现任务 ID 持久化；刷新后只能看文档列表的 pending，等 ready 后再刷新 |
| `tests/test_web_flow.py` | 未创建；当前只有人工浏览器验证 |
| 移动端知识库切换 | `<900px` 隐藏侧栏，暂未提供替代入口；课堂演示以 1280×800 为准 |
| 真正的登录 / 工作区下拉 | 按契约降级为粘贴令牌 + 手填 `workspace_id` |
| 断线续传 / 心跳 | 未实现，属成员四已知缺口 |
