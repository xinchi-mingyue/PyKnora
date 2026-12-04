# PyKnora Day03 执行计划（修订版）

> 版本：v0.2
> 生成日期：2026-12-03
> 项目路径：`D:\class_Model3\26-11-30\PyKnora`
> 仓库：https://github.com/xinchi-mingyue/PyKnora
> 起点：`dev` @ `dad58af`（Day02 全部完成，406 passed，CI 全绿）
> 依据：`Day03_学生实战讲义.md`；本仓库 Day02 实际代码与能力边界
> 本文件：Day03 的分工、波次与交付计划。**与讲义冲突时，以本文件的"本仓库适配"为准；与契约冲突时，先改契约再写代码。**

---

## 一、目标与定位

一句话：**在 Day02 的授权检索之上，搭一个"可信 RAG"闭环——能回答就给证据，没证据就拒答，越权就拦截，并用固定评测集证明优化真的有效。**

Day02 解决的是"知识可管理、可授权"；Day03 回答的是"系统凭什么认为这段内容能回答用户的问题，以及它怎么避免把没依据的话说成事实"。

**今天的成功标准不是"回答变长"，而是：**
1. 每次回答都能指出用了哪几个片段、哪个文档版本、哪段位置；
2. 优化前后能在**同一批评测样本**上复现；
3. 无证据、越权、旧引用、超时这四类情况有明确且可测试的行为。

---

## 二、前置条件（Day02 已交付，可直接复用）

| 能力 | Day02 成果 | Day03 怎么用 |
|---|---|---|
| 可信身份 | HMAC-SHA256 签名令牌、三角色矩阵 | deny 用例、引用二次授权的地基 |
| 授权检索 | `POST /workspaces/{wid}/knowledge-bases/{kid}/search` | 基线检索入口，越权断言的基础 |
| 文档版本链 | SHA-256 去重、`current_version_id` 指针 | 评测集里 v1 退出召回的方式 |
| 索引代次 | G1/G2 构建、校验、原子切换、回滚 | 锁定 `index_version` 基线配置 |
| 测试体系 | 406 passed、CI 三 job 全绿 | 在此之上加评测脚本与失败分类 |

**分支约定沿用 Day02**：从 `dev` 开个人分支，PR 回 `dev`；`master` 只接收 `dev` 整体合并；`archive` 冻结。

---

## 三、本仓库适配：与讲义参考仓库的差异（先看这一节）

讲义对应的是一个更完整的参考实现；我们的 Day02 仓库在结构、接口和能力上都不同。**不先对齐这些差异，后面会大面积返工。**

| 维度 | 讲义参考仓库 | 本仓库（Day02 交付） | Day03 处理 |
|---|---|---|---|
| 代码目录 | `src/pyknora/` | `app/` | 所有实现落在 `app/`，不新建 `src/` |
| 接口前缀 | `/api/v1/...` | 无前缀 | 沿用现有路径，不搬前缀 |
| 会话/消息/运行 | 已有 conversations、messages、agent_runs | **没有** | Day03 新增（迁移 003，见 §四） |
| 问答接口 | SSE 流式 | **没有** | Day03 先做同步 JSON；SSE 延后 Day4 |
| 模型网关 | 已有真实/stub 网关 | **没有** | Day03 新增 `chat_gateway.py`，默认 stub |
| 检索方式 | pgvector + pg_trgm 混合 | **仅关键词 ILIKE，无 score** | 先补 `score` 与 `mode`；向量部分不做（见 §六） |
| 旧版本语义 | `superseded` 状态 | **无此状态**，靠 `current_version_id` | 统一表述为"当前版本指针"，不新增状态 |
| 评测集 | `eval/rag_eval_set.json` 已存在 | **没有** | Day03 接入/自建（见 §七） |
| seed 方式 | 注册接口建账号 | **无注册/工作区接口** | 用 SQL 脚本 seed（见 §七） |
| 语料格式 | .doc / .pdf 直接解析 | 上传只收 `.txt` / `.md` | 评测前转 `.md`，不扩展上传格式 |
| 证据门控 | 有向量/词法阈值 | 检索无分数 | 先规则门控，阈值由 `trgm` 分或命中规则给出 |

### 3.1 本轮范围决定（需要全组认同）

1. **检索优化只做 A 或 B-lite，不做完整 B**
   - A：受控查询规范化/同义词扩展（如"旅馆费"→"住宿费用"）；
   - B-lite：`pg_trgm` 相似度排序 + 关键词命中的简单融合；
   - **不引入 embedding、不加 vector 列、不接 Rerank**；完整 B（向量 + RRF + Reranker）记入 Day4+。
2. **问答链路先做同步 JSON**：`POST /conversations/{cid}/messages` 返回 `ChatResponse`；SSE 流式延后 Day4。
3. **模型默认 stub**：stub 从证据里拼出确定性回答，用于测试引用/拒答；真实模型通过环境变量可选接入，不作为评测基线。
4. **语料转换而不是扩展上传**：三份 `.doc`/`.pdf` 转成 `.md` 存入 `eval/corpus/`，保留转换脚本与说明；上传接口仍只收 txt/md。
5. **语义充分性判别器"可选做"**：先做规则门控；`SUPPORTED / INSUFFICIENT / CONFLICTING` 若做，必须保留理由与证据 ID，并用标注样本评估误放行/误拒答。

---

## 四、Day03 数据模型与接口（新增，契约 v0.5）

### 4.1 迁移 003（`migrations/003_day03_chat.sql`）

| 表 | 关键字段 | 用途 |
|---|---|---|
| `conversations` | `id`、`workspace_id`、`user_id`、`created_at` | 会话；归属工作区 |
| `messages` | `id`、`conversation_id`、`role`、`content`、`status`、`run_id`、`created_at` | 用户/助手消息；`status` 见运行状态 |
| `message_citations` | `id`、`message_id`、`chunk_id`、`document_version_id`、`start_offset`、`end_offset`、`quote_hash` | 回答引用；不存正文 |
| `agent_runs` | `id`、`conversation_id`、`user_id`、`status`、`error_code`、`started_at`、`finished_at`、`usage` | 运行记录与停止状态 |

**约定**：
- `messages.status` / `agent_runs.status` 取值：`running`、`completed`、`abstained`、`cancelled`、`timed_out`、`failed`；终态只写一次。
- `quote_hash` = 引用片段文本的 SHA-256；读取时复核，防片段被替换。
- 不新建 `citations` 主表替代 Day02 的 `cid = indexed_chunks.id`；`message_citations` 只服务"回答里的引用"。

### 4.2 接口（契约 v0.5 候选）

| # | 方法 & 路径 | 行为 | 最低角色 |
|---|---|---|---|
| 1 | `POST /workspaces/{wid}/conversations` | 建会话，绑定可访问的 kb 集合 | 成员 |
| 2 | `POST /conversations/{cid}/messages` | 提问；返回回答、引用、状态；`Accept: text/event-stream` 时预留 SSE | 成员 |
| 3 | `GET /conversations/{cid}/messages` | 历史消息（分页） | 会话所属人 |
| 4 | `POST /agent-runs/{run_id}/cancel` | 取消运行（进程内尽力而为） | 运行发起人 |
| 5 | `GET /agent-runs/{run_id}` | 查询运行状态与原因 | 运行发起人 |
| 6 | `POST .../knowledge-bases/{kid}/search`（扩展） | 请求体加 `mode: keyword \| trgm`；响应加 `score` | 成员 |

**安全约束**：
- 会话绑定集合必须与"当前可读集合"取交集；SQL 按授权集合过滤，**不把受限片段交给模型**。
- 跨工作区读 → 404，不泄露资源标题。
- 引用落库前复核：KB 可读、文档未删、`current_version_id` 仍是该版本；任一不满足即剔除。

### 4.3 请求 / 响应 schema 与错误码（必须统一）

**建会话**

```
POST /workspaces/{wid}/conversations
body: {"kb_ids": ["<uuid>", "..."]}        # 可省略；省略时取该工作区全部可读 kb
201: {"conversation_id": "...", "workspace_id": "...", "kb_ids": ["..."], "created_at": "..."}
```

**提问**

```
POST /conversations/{cid}/messages
body: {"content": "员工每月几号发薪？"}
200: {
  "run_id": "...",
  "status": "completed | abstained | failed | timed_out | cancelled",
  "message": {
    "id": "...",
    "content": "……",
    "citations": [
      {
        "citation_id": "...",
        "chunk_id": "...",
        "document_id": "...",
        "document_version_id": "...",
        "document_name": "员工手册v2.md",
        "source_position": {"char_start": 0, "char_end": 20, "section": "..."},
        "quote_hash": "sha256..."
      }
    ]
  },
  "usage": {"evidence_count": 3, "retrieval_ms": 12, "output_chars": 80}
}
```

> SSE 本轮不做：即使请求带 `Accept: text/event-stream`，也返回 JSON；Day4 再实现。

**其他**

```
GET  /conversations/{cid}/messages?limit=50&before=<id>
200: {"items": [{"id","role":"user|assistant","content","status","created_at"}]}

POST /agent-runs/{run_id}/cancel
200: {"run_id":"...","status":"cancelled"}     # 非发起人 → 404
GET  /agent-runs/{run_id}
200: {"run_id","status","error_code","started_at","finished_at"}
```

**错误码**

| 状态 | code | 场景 |
|---|---|---|
| 401 | `unauthenticated` | 缺令牌/过期/签名错 |
| 403 | `forbidden` | 身份有效但角色不足（写操作） |
| 404 | `not_found` | 资源不存在、跨工作区、会话不属于当前用户 |
| 409 | `conflict` | 会话已关闭 / 运行已终态时取消 |
| 422 | `validation_error` | 请求体字段缺失或类型错误 |

**授权规则**：会话只能被创建者读取；消息必须属于该会话；`kb_ids` 必须是"当前用户在该工作区可读集合"的子集。

### 4.4 骨架清单（开工前必须存在）

> 这张表是"文件级"的交付清单。组员开分支前先对照一遍：缺哪个文件，就知道自己或别人还差什么。

#### 目录骨架（✅ 已有 / ⬜ 待建）

```text
PyKnora/
├── app/                                  # 应用代码（不是 src/pyknora/）
│   ├── api/
│   │   ├── conversations.py              ✅ 建会话/提问/列消息        成员五
│   │   ├── agent_runs.py                 ✅ 取消/查状态              成员五
│   │   └── （既有 workspaces/knowledge_bases/documents/search/citations/generations）
│   ├── services/
│   │   ├── chat.py                       ✅ 问答管线（validate→retrieve→gate→generate→citations→persist）  成员五
│   │   ├── chat_gateway.py               ✅ ChatGateway 协议 + StubGateway                              成员五
│   │   ├── evidence.py                   ⬜ 门控规则（无候选/低分/关键事实缺失）                        成员四
│   │   └── （既有 knowledge_bases/document_versions/indexing/index_migration/citations/search）
│   ├── repositories/
│   │   ├── chat.py                       ✅ 会话/消息/引用/运行 SQL      成员五
│   │   └── （既有 documents/indexing/knowledge_bases/memberships）
│   └── main.py                           ✅ 注册 conversations/agent_runs 两个 router                成员五
│
├── migrations/
│   ├── 001_init.sql                      ✅ 9 张表
│   ├── 002_add_failure_reason.sql        ✅
│   └── 003_day03_chat.sql                ✅ conversations/messages/message_citations/agent_runs       成员五
│
├── tests/
│   ├── test_chat_api.py                  ✅ 会话/消息接口 401/404/201/200                            成员五
│   ├── test_chat_gateway.py              ✅ stub 输出、E9 越界、无证据不调用                            成员五
│   ├── test_eval_metrics.py              ✅ Recall/Precision/P95 边界                                成员五
│   ├── test_chat_abstain.py              ⬜ 无证据/低分/拒答文案                                      成员一
│   ├── test_deny.py                      ⬜ 跨区检索/会话/引用 404                                    成员一
│   ├── test_stop_conditions.py           ⬜ 取消/超时/预算                                          成员一
│   ├── test_citations.py                 ⬜ 编号越界/撤权/删除/旧版本/quote_hash                      成员四
│   ├── test_evidence_gate.py             ⬜ EV-01～EV-04                                          成员四
│   └── test_retrieval_score.py           ⬜ mode 切换与 score                                      成员三
│
├── eval/
│   ├── rag_eval_set.json                 ✅ 45 题（35 answer / 5 abstain / 5 deny）
│   ├── seed_state.json                   ✅ ws-a/ws-b、kb、document、version 的 ID
│   ├── corpus/
│   │   ├── 员工手册v1.md                 ✅
│   │   ├── 员工手册v2.md                 ✅
│   │   ├── 基本财务管理制度.md           ✅
│   │   └── README.md                     ✅ 来源、哈希、转换说明
│   ├── run_eval.py                       ✅ seed / run --mode keyword|trgm --out                   成员五
│   ├── baseline_config.yaml              ⬜ 基线配置快照                                            成员三
│   └── results/                          ✅ baseline_keyword.json（候选待 M3）
│
├── scripts/
│   └── seed_eval.py                      ✅ 建 ws-a/ws-b 并导入语料
│
└── docs/Day03/
    ├── 00-开工约定.md                    ✅ 接口/时段/stub/评测/分支约定
    ├── Day03-执行计划.md                 ✅ 本文件
    ├── 01-优化选型.md                    ⬜ 成员三
    ├── 02-固定评测集与口径.md            ⬜ 成员二
    ├── 03-基线评测报告.md                ⬜ 成员三 + 成员五
    ├── 04-优化前后对比.md                ⬜ 成员三 + 成员五
    ├── 05-失败样本记录.md                ⬜ 成员二
    ├── 06-可信证据与引用设计.md          ⬜ 成员四
    ├── 07-拒答停止与安全测试.md          ⬜ 成员一
    └── 08-AI协作与问题清单.md            ⬜ 全员，成员五汇总
```

#### A. 已完成（已提交 dev）

| 文件 | 内容 | 负责人 | 状态 |
|---|---|---|---|
| `docs/Day03/Day03-执行计划.md` | 本计划 | 成员五 | ✅ |
| `docs/Day03/00-开工约定.md` | 接口/时段/stub/评测/分支约定 | 成员五 | ✅ |
| `eval/rag_eval_set.json` | 45 题（35 answer / 5 abstain / 5 deny） | 成员二 | ✅ |
| `eval/corpus/员工手册v1.md`、`v2.md` | ws-a 语料 | 成员二 | ✅ |
| `eval/corpus/基本财务管理制度.md` | ws-b 语料 | 成员二 | ✅ |
| `eval/corpus/README.md` | 来源、哈希、转换说明 | 成员二 | ✅ |
| `eval/seed_state.json` | seed 产出的 ws/kb/doc/version ID | 成员五 | ✅ |
| `scripts/seed_eval.py` | 建 ws-a/ws-b 并导入语料 | 成员五 | ✅ |

#### B. 成员五骨架（已建成）

> **状态：8 项已全部建成并提交 dev（`4150e3b`，CI #39 三个绿）。**
> 迁移已应用到共享库 `pyknora`；`pytest` 全量 417 passed。

| # | 文件 | 内容 | 验收 | 状态 |
|---|---|---|---|---|
| 1 | `migrations/003_day03_chat.sql` | `conversations`、`messages`、`message_citations`、`agent_runs` 四表 + 索引 | 迁移连跑两遍不报错；CI 通过 | ✅ |
| 2 | `app/repositories/chat.py` | 会话/消息/引用/运行的 SQL 函数 | 单测覆盖；SQL 不写在 service | ✅ |
| 3 | `app/api/conversations.py` | 建会话、提问、列消息 3 条路由 | `/docs` 可见；401/404 正确 | ✅ |
| 4 | `app/api/agent_runs.py` | 取消、查状态 2 条路由 | 非发起人 404；终态取消 409 | ✅ |
| 5 | `app/main.py` | 注册上述两个 router | `/openapi.json` 出现 5 条新路径 | ✅ |
| 6 | `app/services/chat_gateway.py` | `ChatGateway` 协议 + `StubGateway` + `ABSTAIN_MESSAGE` | `test_chat_gateway.py` 通过 | ✅ |
| 7 | `app/services/chat.py` | 管线骨架：validate → retrieve → gate → generate → citations → persist | `test_chat_api.py` 通过（无证据 abstained） | ✅ |
| 8 | `eval/run_eval.py` | `seed` / `run --mode keyword\|trgm --out`，输出 cases + summary | 能跑出 45 条 cases；`test_eval_metrics.py` 通过 | ✅ |

#### C. 待建骨架（其他成员）

| # | 文件 | 内容 | 负责人 | 依赖 |
|---|---|---|---|---|
| 1 | `app/services/evidence.py` | 门控规则：无候选/低分/关键事实缺失 | 成员四 | 迁移 003 + 检索 score |
| 2 | `tests/test_evidence_gate.py` | EV-01～EV-04 | 成员四 | 同上 |
| 3 | `tests/test_citations.py` | 编号越界、撤权、删除、旧版本、`quote_hash` | 成员四 | chat 管线 |
| 4 | `tests/test_deny.py` | 跨区检索/会话/引用 404 | 成员一 | 会话接口 |
| 5 | `tests/test_chat_abstain.py` | 无证据/低分/拒答文案 | 成员一 | chat 管线 |
| 6 | `tests/test_stop_conditions.py` | 取消/超时/预算 | 成员一 | `agent_runs` |
| 7 | `tests/test_retrieval_score.py` | `mode` 切换与 `score` | 成员三 | 检索扩展 |

#### D. 最小可运行顺序（缺一步都跑不通）

```
003 迁移
  → chat 仓储
    → 建会话/列消息接口
      → stub 网关
        → chat 管线（先支持 abstained）
          → 提问接口
            → run_eval（检索层）
              → 门控/引用（成员四）
                → 拒答/取消测试（成员一）
```

**完成定义**：

- `/openapi.json` 出现 5 条新路径；
- `pytest` 全绿（至少新增 6 个测试文件）；
- `uv run python eval/run_eval.py run --mode keyword --out eval/results/baseline_keyword.json` 能产出 45 条 cases + summary。

---

## 五、五人分工

| 人 | Day03 负责 | 评分要点 | 依赖 |
|---|---|---|---|
| **成员一** | deny/abstain 安全：三类拒答行为、提示词注入测试、取消/超时测试、引用打开二次授权 | 权限拦截率、拒答安全 | Day02 鉴权、角色矩阵 |
| **成员二** | 评测集口径：45 题、语料转换、失败样本台账、版本语义（当前版本指针） | 评测集与基线可信度 | 文档版本链 |
| **成员三** | 基线检索与优化：`score` + `mode`、选 A 或 B-lite、A/B 对照、一键切回 | 检索优化可复现 | 索引代次、检索 |
| **成员四** | 证据与引用：门控规则、`[E1]..[En]`、`quote_hash`、引用复核与二次授权 | **可信证据与引用（25 分）** | 检索/引用接口 |
| **成员五** | 迁移 003、问答接口与 stub 网关、评测框架、CI、E2E 联调、最终集成与评审 | 工程闭环 | 全员 |

> 不强制按角色分工；人数不足可合并，但"证据与引用"必须有明确负责人。

### 5.1 任务卡（成员不变，按波次拆分）

#### 成员一 · 权限与拒答安全

| # | 任务 | 产出/文件 | 验收 | 时段 |
|---|---|---|---|---|
| M1-1 | deny 用例：A 的凭证请求 B 的 kb（检索/会话/引用）→ 404，响应不含 B 标题/正文 | `tests/test_deny.py` | pytest 全绿；`run_eval` deny 5/5 | W1 |
| M1-2 | 三类拒答：无证据 / 证据冲突 / 无权限，固定文案与状态分开 | `tests/test_chat_abstain.py`（与成员五协作） | `status=abstained`、无引用、无业务数字 | W2–W3 |
| M1-3 | 提示词注入：文档内指令不得改变系统规则/权限 | `tests/test_injection.py` | 注入样本不改变行为 | W3 |
| M1-4 | 取消/超时/预算：逐 token 检查、终态只写一次 | `tests/test_stop_conditions.py` | cancelled/timed_out 状态正确 | W3 |
| M1-5 | 引用打开二次授权：撤权/删除/旧版本 → 404 | 与 M4-3 对接 | 旧链接不恢复受限内容 | W3 |

#### 成员二 · 评测集、语料与失败台账

| # | 任务 | 产出/文件 | 验收 | 时段 |
|---|---|---|---|---|
| M2-1 | 语料转换：`.doc`/`.pdf` → `.md`，保留章节标题、编号、全角字符 | `eval/corpus/` + 转换说明 | 三份语料可被上传；Q16–Q19、Q44 能命中 | W0 |
| M2-2 | 评测集对齐：`gold_document` 改 `.md`；核对 v1/v2 在 Q41–Q45 五处是否真有差异 | `eval/rag_eval_set.json` | 45 题可解析；版本类样本有区分力 | W0 |
| M2-3 | seed 数据设计：ws-a/ws-b、用户 A/B、成员关系、KB；与成员五的 `seed_eval.py` 对接 | `eval/seed_plan.md` | A 只能进 A、B 只能进 B | W0 |
| M2-4 | 失败样本台账：至少 3 条，按十类归档 | `docs/Day03/05-失败样本记录.md` | 每条有阶段、根因、复测 | W1–W3 |
| M2-5 | 判定口径文档：title + facts、NFKC + 去空白 | `docs/Day03/02-固定评测集与口径.md` | 与 `run_eval.py` 一致 | W1 |

#### 成员三 · 基线检索与一种优化

| # | 任务 | 产出/文件 | 验收 | 时段 |
|---|---|---|---|---|
| M3-1 | 检索加 `score` 与 `mode: keyword\|trgm` | `app/repositories/indexing.py`、`app/api/search.py` | `tests/test_retrieval_score.py` 通过 | W0–W1 |
| M3-2 | 跑通基线：Recall@5、Precision@5、deny/abstain、P95 | `eval/results/baseline_*.json`、`docs/Day03/03-基线评测报告.md` | 数字可复现，注明分母/环境 | W1 |
| M3-3 | 选型：A（查询规范化）或 B-lite（trgm 排序），至少 3 条失败样本支撑 | `docs/Day03/01-优化选型.md` | 写清另两类不优先的理由 | W1 |
| M3-4 | 实现优化 + `mode` 开关 + 同集 A/B | 代码 + `eval/results/candidate_*.json` | 一键切回 `keyword` | W2 |
| M3-5 | 退化记录与对比报告 | `docs/Day03/04-优化前后对比.md` | 记录退化样本与成本 | W3 |

#### 成员四 · 证据与可信引用

| # | 任务 | 产出/文件 | 验收 | 时段 |
|---|---|---|---|---|
| M4-1 | 证据门控规则：无候选/低分/关键事实缺失 → 不生成 | `app/services/evidence.py`、`tests/test_evidence_gate.py` | 阈值由基线分数分布校准 | W1–W2 |
| M4-2 | 引用编号：只接受 `[E1]..[En]`，越界丢弃 | `app/services/chat.py`（与成员五协作） | `tests/test_citations.py` | W2 |
| M4-3 | `message_citations` + `quote_hash`：落库前复核、读取二次授权 | 仓储/服务 + `tests/test_citations.py` | 撤权/删除/旧版本全部拒绝 | W2–W3 |
| M4-4 | 相关性 vs 充分性：EV-01～EV-04 用例与判别结果 | `docs/Day03/06-可信证据与引用设计.md` | 相关但不足的样本不输出结论 | W3 |
| M4-5 | 与成员一对接 SAFE-06/07/08（伪造引用、撤权、删除） | 测试用例 | 与 M1-5 同时通过 | W3 |

#### 成员五 · 框架、集成与收口

| # | 任务 | 产出/文件 | 验收 | 时段 |
|---|---|---|---|---|
| M5-1 | 迁移 003：`conversations`、`messages`、`message_citations`、`agent_runs` | `migrations/003_day03_chat.sql` | 可重复执行；CI 迁移两遍通过 | W0 |
| M5-2 | 会话/消息/运行接口 + stub 网关 + 问答管线（JSON） | `app/api/conversations.py`、`agent_runs.py`、`services/chat.py`、`chat_gateway.py` | `tests/test_chat_api.py` | W0–W2 |
| M5-3 | 评测框架：`seed_eval.py`、`run_eval.py`、`baseline_config.yaml` | `eval/`、`scripts/seed_eval.py` | 能 seed、能跑 45 题、出 JSON 结果 | W1 |
| M5-4 | CI 新测试 + 全量回归 + E2E 联调 | `.github/workflows/ci.yml`、`tests/` | 全绿；新测试进 CI | W3 |
| M5-5 | 文档 08 汇总、评审演示、硬门槛自查 | `docs/Day03/08-AI协作与问题清单.md` | 五条硬门槛逐条有证据 | W4 |

### 5.2 关键路径与并行关系

```
M5-1 迁移 ─→ M5-2 问答接口/网关 ─→ M4-1/2/3 门控与引用 ─→ M5-4 集成回归
                        │
M2-1/2 语料与评测集 ─→ M5-3 评测框架 ─→ M3-2 基线 ─→ M3-4 优化 ─→ M3-5 对比
                        │
M3-1 检索 score ────────┘

M1-1 deny 可先基于现有检索开跑（不阻塞 M5-2）；M1-2/3/4 依赖问答接口。
```

**最先动的三件（W0）**：M5-1 迁移、M2-1/2 语料与评测集、M3-1 检索 score。
**最晚收口的三件（W4）**：M5-4 全量回归、M3-5 对比报告、M5-5 硬门槛自查。

### 5.3 时段容量对齐（W 只是优先级，不是硬截止）

| 标签 | 实际可用时段 | 可承载的任务量 | 说明 |
|---|---|---|---|
| W0 | 08:30–09:30（1h） | 锁定配置、迁移骨架、语料初转 | 只做“定义/骨架”，不追求完成 |
| W1 | 09:45–12:00（2h15） | 检索 score、基线、评测框架、deny 骨架 | 上午主战场，允许任务跨到下午 |
| W2 | 14:00–15:50（1h50） | 门控、引用、优化实现、拒答 | 下午主战场 |
| W3 | 16:00–16:50（50min） | 集成、回归、对比初稿 | 不再开新功能 |
| W4 | 17:00–18:00（1h） | 评审、补文档、硬门槛自查 | 只收口 |

**执行规则**：

- 任务卡上的 W1/W2 表示“优先级与目标窗口”，不是“必须在该窗口内做完”；
- 到 W3 仍未完成的功能，**停止开发，转为已知缺口**，写进 `08-AI协作与问题清单.md`；
- 每天 12:00 与 16:00 两次合并检查点，未通过 CI 的分支不进 dev。

---

## 六、检索评分与证据门控（新增）

### 6.1 先给检索加分数

当前 `search_chunks` 只做 `content ILIKE %query%`，返回无分数。Day03 需要：

- SQL 增加 `similarity(content, query)`（`pg_trgm`）作为 `score`；
- 接口返回 `items[].score`；
- 请求体新增 `mode`：`keyword`（默认，保持 Day02 行为）| `trgm`（按相似度排序）；
- 两种模式在同一评测集上可切换，作为 A/B 对照开关。

### 6.2 门控第一版（规则）

```
无候选                         → abstain（固定文案，不进入生成）
top1.score < 阈值              → abstain（阈值由评测集校准，记录下来）
命中证据不含问题关键实体/数字   → abstain 或 INSUFFICIENT（规则版）
```

- 阈值不能拍脑袋：先在 baseline 上跑一遍，记录 answer/abstain 两组的分数分布，再定。
- **语义充分性判别**（SUPPORTED/INSUFFICIENT/CONFLICTING）为可选增强，不允许用 `len(evidences) > 0` 冒充充分。

### 6.3 引用校验

- 生成后只接受落在本次证据编号内的 `[E1]..[En]`；越界标记直接丢弃。
- 落库前逐条复核 KB/文档/版本；读取时再次鉴权，并用 `quote_hash` 复核。
- 回答有效引用为空时，整体降级为 `abstained`。

### 6.4 stub 网关输出约定（测试基准）

`app/services/chat_gateway.py` 提供统一接口：

```python
class ChatGateway(Protocol):
    def generate(self, question: str, evidences: list[dict]) -> str: ...
```

**默认 `StubGateway` 行为**（确定性，CI 与评测都用它）：

| 场景 | 输出 |
|---|---|
| 有证据 | `根据 [E1]：<第一条证据前 40 字>。`（只引用 E1，保证可预测） |
| 环境变量 `STUB_CITATION="E9"` | 故意输出 `[E9]`，用于测试“越界引用被丢弃” |
| 无证据 | **网关不会被调用**；门控在生成前已拒答 |

**统一文案**：

```
ABSTAIN_MESSAGE = "根据当前知识库中的资料，无法确认这个问题的答案。"
```

- 拒答时 `message.content` 必须等于该文案，`citations=[]`；
- 引用编号由**管线**分配（`[E1]..[En]` 对应本次证据顺序），stub 只负责按编号拼文本；
- 真实模型通过 `CHAT_PROVIDER=openai` 可选接入，**不作为评测基线**。

---

## 七、评测集与语料处理（新增）

### 7.1 评测集

- 来源：教师提供的 `rag_eval_set.json`（45 题：35 answer、5 deny、5 abstain）；若拿不到，按同一 schema 自建，但必须全组评审。
- 放置：`eval/rag_eval_set.json`。
- 字段（沿用讲义）：

```json
{
  "id": "Q03",
  "workspace": "ws-a",
  "question": "员工每月几号发薪？",
  "expected_behavior": "answer",
  "expected_facts": ["每月 15 日"],
  "gold_chunk_ids": ["salary-v2-c01"],
  "gold_document": "员工手册v2.md",
  "category": "fact"
}
```

### 7.2 语料

- 三份原始文档（员工手册 v1/v2、财务制度）转成 `.md`，存 `eval/corpus/`；转换脚本/说明一并提交。
- v1/v2 通过 `POST /documents/{did}/versions` 表达版本关系；**v1 退出召回靠 `current_version_id` 指向 v2**，不新增 `superseded` 状态。
- 财务制度放在工作区 B，作为 deny 样本的越权目标。

### 7.3 seed 与判定

- `scripts/seed_eval.py`：用 SQL 建评测工作区 A/B、用户、成员关系、知识库；再调用现有上传接口导入 `.md`；输出 `eval/seed_state.json`（`kb_id`、`version_id`、`content_sha256`）。
- 判定口径：`title` 含 `gold_document` **且** `text` 含全部 `expected_facts`；两侧 NFKC + 去空白归一化。
- deny：A 的凭证请求 B 的 kb → 期望 **404**，响应不含 B 的标题/正文。
- abstain：`status == abstained`，且无引用、无业务数字。

### 7.4 指标

| 指标 | 口径 |
|---|---|
| Recall@5 | 前 5 覆盖的 gold 片段数 ÷ 该题 gold 总数；无 gold 的题不计入分母 |
| Precision@5 | 前 5 中 gold 片段数 ÷ 实际返回数（≤5） |
| 引用准确率 | 内容与定位都正确的引用数 ÷ 被核验引用总数 |
| 无答案拒答准确率 | 正确 abstain 的题数 ÷ abstain 题总数 |
| 权限拦截率 | 正确 404 的 deny 数 ÷ deny 总数 |
| 延迟 P95 | 记录环境、并发、样本数；小样本要写局限 |

### 7.5 `run_eval.py` CLI 与结果 schema（必须固定）

**命令**

```powershell
# 1) 建评测工作区、用户、KB 并导入语料（幂等）
uv run python eval/run_eval.py seed

# 2) 基线
uv run python eval/run_eval.py run --mode keyword --out eval/results/baseline_keyword.json

# 3) 候选
uv run python eval/run_eval.py run --mode trgm --out eval/results/candidate_trgm.json
```

**`eval/seed_state.json`**（seed 输出，供 run 与报告引用）

```json
{
  "generated_at": "2026-12-03T09:00:00+08:00",
  "ws_a": {"workspace_id": "...", "kb_id": "...", "user_id": "..."},
  "ws_b": {"workspace_id": "...", "kb_id": "...", "user_id": "..."},
  "documents": [
    {"name": "员工手册v2.md", "document_id": "...", "version_id": "...", "sha256": "..."}
  ]
}
```

**结果 JSON**（每轮一个文件）

```json
{
  "meta": {
    "commit": "dad58af",
    "dataset_sha256": "...",
    "mode": "keyword",
    "top_k": 5,
    "started_at": "...",
    "duration_s": 12.3,
    "seed_state": "eval/seed_state.json"
  },
  "summary": {
    "n": 45,
    "recall_at_5": 0.0,
    "precision_at_5": 0.0,
    "deny_pass": 0,
    "deny_total": 5,
    "abstain_pass": 0,
    "abstain_total": 5,
    "p50_ms": 0,
    "p95_ms": 0
  },
  "cases": [
    {
      "id": "Q03",
      "question": "员工每月几号发薪？",
      "expected_behavior": "answer",
      "retrieved": [
        {"chunk_id": "...", "document_name": "员工手册v2.md", "score": 0.42}
      ],
      "hit": true,
      "latency_ms": 8,
      "status": "completed"
    }
  ]
}
```

**要求**：`summary` 的数字必须能从 `cases` 重算；`meta` 必须能定位到提交、数据集哈希和 seed 快照。

---

## 八、波次推进

### 波次 0 · 锁定基线（08:30–09:30，全员）

- 定 `dev` 提交、评测集哈希、语料版本、`mode`、`top_k`、模型（stub）——写进 `eval/baseline_config.yaml`。
- 成员二交 45 题与语料转换；成员五建迁移 003 与 `docs/Day03/` 骨架；全员认领文档。
- **未锁定配置前不跑"优化对比"**。

### 波次 1 · 跑通基线 + 失败分类（09:45–10:45）

- 成员五/三：串起"检索 → 证据 → stub 回答 → 引用"同步链路，跑基线指标。
- 成员二：失败样本按十类归档，至少 3 条能支撑选型。
- 成员四：接证据编号与引用复核；成员一：写 deny 用例与注入测试。

### 波次 2 · 选一条路线做 A/B（11:00–12:00）

- 只选 **A（查询优化）** 或 **B-lite（trgm 排序/简单融合）** 之一。
- 必须有 `mode` 开关，能一键切回 `keyword` 基线。
- 记录：为什么另两类不优先、预期受益指标、退化样本。

### 波次 3 · 硬骨头（14:00–15:50）

- 成员四：相关性 vs 充分性、`[E1]..[En]`、`quote_hash`、落库前复核、读取二次授权。
- 成员一：无证据 / 冲突 / 无权限三种拒答分开；片段按不可信数据处理；取消/超时/预算。
- 成员五：`agent_runs` 状态落库，终态恰好一次；进程内取消限制写进风险。

### 波次 4 · 收口（16:00–16:50）

- E2E 全流程；同评测集跑基线与候选；补 8 份文档；按硬门槛逐条自查。

### 评审（17:00–18:00）

- 演示"基线 → 修改 → 复测"，随机抽样本；交叉评审无证据/越权/伪造引用/旧版本。

---

## 九、交付物清单

### 9.1 代码（全部在 `app/`）

```
app/api/conversations.py       会话与消息
app/api/agent_runs.py          取消与状态
app/services/chat.py           问答管线（validate_scope → retrieve → gate → generate → citations → persist）
app/services/chat_gateway.py   stub/真实模型网关
app/services/evidence.py       门控与（可选）充分性判别
app/repositories/chat.py       conversations/messages/citations/runs 的 SQL
migrations/003_day03_chat.sql
```

检索扩展：`app/repositories/indexing.search_chunks` 加 `score` 与 `mode`。

### 9.2 评测

| 文件 | 内容 |
|---|---|
| `eval/rag_eval_set.json` | 45 题固定评测集 |
| `eval/corpus/` | 三份语料的 `.md` + 转换说明 |
| `scripts/seed_eval.py` | 建评测工作区/用户/KB 并导入语料 |
| `eval/run_eval.py` | 评测执行（seed/run，`--mode keyword|trgm`） |
| `eval/baseline_config.yaml` | 基线配置快照 |
| `eval/results/` | `baseline_*.json`、`candidate_*.json` |

### 9.3 文档（`docs/Day03/`，8 份，带负责人）

| # | 文档 | 负责人 |
|---|---|---|
| 1 | `01-优化选型.md` | 成员三 |
| 2 | `02-固定评测集与口径.md` | 成员二 |
| 3 | `03-基线评测报告.md` | 成员三 + 成员五 |
| 4 | `04-优化前后对比.md` | 成员三 + 成员五 |
| 5 | `05-失败样本记录.md` | 成员二 |
| 6 | `06-可信证据与引用设计.md` | 成员四 |
| 7 | `07-拒答停止与安全测试.md` | 成员一 |
| 8 | `08-AI协作与问题清单.md` | 全员，成员五汇总 |

**评分 100 分中，"可信证据与引用"占 25 分最重。**

---

## 十、五条硬门槛与验收方式

| # | 门槛 | 怎么验 |
|---|---|---|
| 1 | 越权资料不进检索结果、模型上下文、引用响应 | `pytest tests/test_deny.py`；`run_eval` deny 5/5；响应不含 B 标题/正文 |
| 2 | 无证据不编造业务事实 | `pytest tests/test_chat_abstain.py`；`run_eval` abstain 5/5 |
| 3 | 不接受编造引用，原文访问重新授权 | `pytest tests/test_citations.py`（伪造 `[E9]`、撤权、删除、旧版本） |
| 4 | 基线与候选可复现、有真实记录 | 两次 `run_eval --mode keyword|trgm` + `results/` 文件 |
| 5 | 优化可一键切回基线 | 改 `mode` 即可复跑；对比报告记录退化样本 |

## 十一、CI 与测试

- CI 继续跑 `lint / test / gitleaks`；新增测试必须进 `tests/`：
  - `test_chat_abstain.py`：无证据、低分、拒答文案；
  - `test_citations.py`：编号越界、撤权、删除、旧版本、`quote_hash`；
  - `test_deny.py`：跨区检索/会话/引用 404，不含敏感标记；
  - `test_retrieval_score.py`：`mode` 切换与 `score` 字段。
- 模型默认 stub，CI 不依赖真实 API。
- `eval/run_eval.py` 不进 CI（耗时/依赖语料），评审前本地跑并提交结果。

### 11.1 分支与合并节奏

| 项 | 约定 |
|---|---|
| 分支名 | `feature/day03-<模块>`（如 `feature/day03-chat`） |
| 起点 | 从 `dev` 切出；开工前 `git pull origin dev` |
| **`dev`** | **不设保护**：可直接 push，也可开分支后自己合入 |
| **`master`** | 已保护：Require PR + `lint`/`test`/`gitleaks` + 分支最新；只接收 `dev` 整体合并 |
| 直推规则 | push 前先 pull；CI 红 30 分钟内修或 `git revert`；禁止 force push |
| 合并检查点 | **12:00**、**16:00**；全量测试绿 + 分支最新 |
| 评审 | 成员五 review 全部；模块负责人 review 相关部分 |
| 冲突处理 | 迁移文件、`app/main.py`、`docs/Day03/` 由成员五统一解 |
| 交付前 | `dev` 整体合 `master`，跑全量 + 硬门槛自查 |

**PR 描述模板（三行，开 PR 时用）**：

```
改了什么：……
怎么验的：命令 / 测试名 / 结果
已知缺口：……
```

## 十二、两个最容易踩的坑

- **先查数据，再谈换算法**：讲义实测里，修正 v1/v2 语义与 9 题标注口径，Recall 从 0.657 升到 0.943，远大于换算法的影响。优化前先排除版本、标注、语料问题。
- **deny 和 abstain 不能混**：deny 是 A 的凭证请求 B 的资源，期望 404 且不泄露；abstain 是无证据可答。两者分开统计、分开测试。

## 十三、边界与不做的事

- 完整 B（向量 + RRF + Rerank）、C（多数据源路由）、Agent 工作流：本轮不做，保留 Day4+。
- SSE 流式、跨进程取消、前端界面：Day4 集成。
- 模型配置、URL 导入、更多文件格式：不在 Day03 范围。
- Day03 是**教学级可信 RAG 闭环**，不等于 P0 全部完成。

## 十四、风险与待办

| # | 风险 | 应对 |
|---|---|---|
| 1 | 无 embedding，B 全量不可行 | 选 A 或 B-lite；B 全量记 Day4 |
| 2 | `.doc`/`.pdf` 转换丢格式 | 只保留文字与条款，转换说明随语料提交 |
| 3 | 规则门控误放行 | 用评测集校准阈值，记录 answer/abstain 分数分布 |
| 4 | 进程内取消多实例无效 | 明确登记，Day4 用 Redis/DB 轮询 |
| 5 | stub 回答过于确定 | 只用于测试引用/拒答，不宣称生成质量 |

## 十五、修订记录

| 版本 | 日期 | 改了什么 |
|---|---|---|
| v0.1 | 2026-12-03 | 初稿：目标、五人分工、四个波次、交付物、五条硬门槛 |
| v0.2 | 2026-12-03 | 按讲义与本仓库差异修订：代码路径改 `app/`；新增 §三 适配差异、§四 数据模型与接口、§六 检索评分与门控、§七 评测集与语料、§十一 CI；`superseded` 改为当前版本指针；明确不做完整 B（无 embedding）；8 份文档加负责人；硬门槛补验收方式 |
| v0.3 | 2026-12-03 | **任务卡划分**：五人成员不变，每人 5 张任务卡（M1-1～M5-5），标出产出文件、验收标准、时段；新增关键路径与并行关系；W0 先动迁移/语料/检索 score，W4 收口回归与硬门槛自查 |
| v0.4 | 2026-12-03 | **补齐五处开工前提**：§4.3 接口请求/响应 schema 与错误码；§5.3 时段容量对齐；§6.4 stub 网关输出约定；§7.5 `run_eval.py` CLI 与结果 schema；§11.1 分支/PR/合并节奏 |
| v0.5 | 2026-12-03 | **补 §4.4 骨架清单**：文件级清单分 A 已完成 / B 成员五待建 / C 其他成员待建；给出最小可运行顺序与完成定义 |
| v0.6 | 2026-12-03 | §4.4 增加**树状目录骨架**（✅ 已有 / ⬜ 待建 + 负责人），与线下表并存：树看结构，表看验收 |
| v0.7 | 2026-12-03 | 骨架落地：树中成员五的 8 项改为 ✅；B 表加状态列并标注 `4150e3b` / CI #39 绿；`results/` 已有 baseline_keyword.json |
| v0.8 | 2026-12-03 | 按组长决定：`dev` 不设保护（可直接 push），`master` 保护并只接收整体合并；补充 03 基线报告、04 对比表头、08 骨架、硬门槛自查表 |
