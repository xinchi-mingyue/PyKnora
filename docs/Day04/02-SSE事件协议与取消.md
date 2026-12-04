# SSE 事件协议与取消（Day04）

> 负责人：成员四
> 依据：`docs/Day04/00-波次0契约对齐.md` v1.4 契约 B、`Day04-执行计划.md` §六、Day04 讲义 §5
> 代码：`app/services/chat.py`（事件流）、`app/services/chat_gateway.py`（`iter_tokens`）、`app/api/conversations.py`（序列化）、`app/api/agent_runs.py`（取消入口）
> 测试：`tests/test_chat_sse.py`（6 条）
> 状态：已实现并通过本地全量 `517 passed`；未实现项见 §8，不写成"已生效"

---

## 1. 为什么使用 SSE

模型生成需要几秒到几十秒。同步等待会让页面长时间空白，用户不知道系统在做什么，也无法在中途取消。
SSE（Server-Sent Events）基于普通 HTTP 长连接，服务端单向持续推送文本事件，浏览器用 `fetch` 就能读，
不需要 WebSocket，也不需要额外协议栈。

本仓库的选择（契约 B1）：

- **同一端点两种模式**：`POST /conversations/{cid}/messages`
  - `{"content": "...", "stream": true}` **且** `Accept: text/event-stream` → `text/event-stream`
  - 其他情况 → Day03 的同步 JSON（形状不变）
- **事件流是唯一事实来源**：同步模式也消费同一个生成器，只是把事件聚合成 JSON；
  不存在"流式一套、非流式另一套"。

---

## 2. 事件类型与字段

线上格式（契约 B2）：

```
id: <从 1 递增的整数>
event: <事件类型>
data: <单行 JSON>

```

| event | 必需字段 | 说明 |
|---|---|---|
| `run_started` | `run_id`、`conversation_id`、`budget` | 第一个事件，创建 run 之后发出 |
| `token` | `text` | 生成片段；拒答时只有一条固定文案 |
| `citation` | `citation_id`、`evidence_rank`、`document_id`、`chunk_id`、`kb_id`、`title` | 每条通过落库前校验的引用一条 |
| `run_completed` | `run_id`、`status`（`completed`/`abstained`）、`usage`、`message_id` | 正常/拒答终态 |
| `run_failed` | `run_id`、`error{code,message,retryable}` | 检索或模型出错 |
| `run_cancelled` | `run_id`、`status: "cancelled"` | 用户取消终态 |

本仓库在必需字段之外还带了这些（便于同步模式复用，消费方可忽略）：
`citation` 事件额外带 `document_version_id`、`document_name`、`start_offset`、`end_offset`、`quote_hash`、`source_position`；
`run_failed` / `run_cancelled` 额外带 `message_id`。

**`citation_id` ≠ `chunk_id`（最容易踩的坑）**

- `citation_id` 是 `message_citations.id`，**只作审计标识**；
- `GET /citations/{cid}` 的 `cid` 是 **`chunk_id`**（`indexed_chunks.id`，Day02 契约 D1.1）；
- 前端点击引用**必须用 `chunk_id` 拼 URL**，用 `citation_id` 会 404。

`usage` 字段：

| 字段 | 含义 |
|---|---|
| `provider` | `stub` / `openai`，用于证明生成层是 Mock 还是真模型（硬门槛 1） |
| `evidence_count` / `retrieval_ms` / `retrieval_mode` | 检索层信息 |
| `output_chars` | 输出字符数（拒答也有） |
| `dropped_citations` | 被剔除的引用编号数 |
| `gate_reason` | 仅拒答：`NO_EVIDENCE` / `LOW_SCORE` / `MISSING_KEY_FACT` / `VERSION_CONFLICT` / `NO_VALID_CITATION` |

---

## 3. 事件顺序与终态

```
run_started
   ├─ 门控不通过 → token(固定拒答文案) → run_completed(abstained)
   └─ 门控通过
        ├─ token*（逐段）
        ├─ 网关异常 → run_failed(dependency_unavailable)
        ├─ 用户取消 → run_cancelled
        └─ citation*（落库校验通过后）→ run_completed(completed)
```

硬约束（契约 B4）：

1. `run_started` 必须是第一个事件；
2. 终态事件（`run_completed` / `run_failed` / `run_cancelled`）**恰好一个**，且是最后一个；
3. 终态之后不再有任何 `token`；
4. 同一流所有事件 `run_id` 相同；
5. **门控在流式之前**：`_retrieve` → `evidence.gate()` → 生成；拒答只发一条固定文案 token；
6. 检索到的证据本身不进事件流，`citation` 只带定位字段；
7. **终态事件发出之前，运行状态与助手消息已落库并提交**（`conn.commit()`），
   断网的客户端事后 `GET /agent-runs/{run_id}` 仍能查到终态。

---

## 4. 前端如何解析拆包

浏览器不能用 `EventSource`：它只支持 GET，且不能带 `Authorization` 头；本端点是 POST + Bearer 令牌。
必须用 `fetch` 读响应流并手动按空行分帧（契约 §5.6）：

```js
const resp = await fetch(`/conversations/${cid}/messages`, {
  method: "POST",
  headers: {
    "Content-Type": "application/json",
    Authorization: `Bearer ${token}`,
    Accept: "text/event-stream",
  },
  body: JSON.stringify({ content: question, stream: true }),
});

const reader = resp.body.getReader();
const decoder = new TextDecoder();
let buffer = "";

for (;;) {
  const { value, done } = await reader.read();
  if (done) break;
  buffer += decoder.decode(value, { stream: true });

  let index;
  while ((index = buffer.indexOf("\n\n")) >= 0) {
    const frame = buffer.slice(0, index);
    buffer = buffer.slice(index + 2);

    let event = "message";
    let data = "";
    for (const line of frame.split("\n")) {
      if (line.startsWith("event: ")) event = line.slice(7);
      else if (line.startsWith("data: ")) data += line.slice(6);
    }
    handle(event, JSON.parse(data));
  }
}
```

要点：

- **按 `\n\n` 分帧**，一次 `read()` 可能拿到半个帧或多个帧，必须缓冲；
- `id` 可用于去重/定位，但本仓库**不支持 `Last-Event-ID` 续传**（已知缺口，见 §8）；
- 收到终态事件后应 `reader.cancel()` 并停止渲染"生成中"。

---

## 5. 服务端取消传播与状态落库

四层链路（契约 §6.3）：

```
① POST /agent-runs/{run_id}/cancel
        ↓ 校验归属 + 非终态（终态返回 409）
② chat_service.request_cancel(run_id)  →  进程内 threading.Event.set()
        ↓
③ 生成循环在每次取 token 之前检查 event.is_set()
        ↓
④ 落库：助手消息 status=cancelled + agent_runs.status=cancelled，提交后再发 run_cancelled
```

实现细节：

- 注册表在 `app/services/chat.py`：`_CANCELS: dict[run_id, threading.Event]`；
- 取消请求可能早于 run 注册（竞态），用 `_CANCEL_BEFORE_START` 暂存，注册时立刻生效；
- 已生成的部分文字**保留**（落库），与"模型中途出错"一致（契约 B6）；
- 生成器 `finally` 里清理注册表，避免泄漏。

**已知限制（如实登记）**：

- 取消标志是**进程内**的：多实例部署时，A 实例的 cancel 不会传到 B 实例正在跑的那次生成。
  当前是单进程部署，所以可用；多实例需要外置（Redis / DB 轮询），未实现。
- 浏览器 `abort()` 只是断开连接，**不等于服务端取消**；要真正停止生成必须调 cancel 接口。
  断线后服务端会继续跑完并落库终态（避免用户刷新页面误杀答案）。

---

## 6. 断线 / 超时 / 模型错误

| 情况 | 行为 |
|---|---|
| 客户端断线 | 服务端继续生成并落库；事后 `GET /agent-runs/{run_id}` 可查终态。**不会**因断线把 run 标成 cancelled |
| 网关抛异常 / 连接失败 / 5xx | 停止生成，保留已生成文字，落库 `status=failed`、`error_code=dependency_unavailable`，发 `run_failed` |
| 检索 / 数据库异常 | 同样发 `run_failed(dependency_unavailable)`，不留"生成中" |
| 空回答 / 引用全部失效 | 整体降级 `abstained`：落库固定拒答文案，发固定文案 token + `run_completed(abstained)`（流式下此前已发出的 token 由前端按终态替换展示） |
| 超时 / 次数预算 | **已实现（2026-12-04 补齐 SAFE-09）**。`run_started.budget` 的三个上限 `{90s, 2048 tokens, 8 evidences}` 生效：超时或超量即停，已生成文字保留并落库（消息 `timed_out`），发 `run_failed`，`error.code=budget_exceeded`、`retryable=false`、`error.limit` 指明触发的是 `duration` 还是 `output_tokens`；取消优先于预算。可用环境变量 `CHAT_BUDGET_MAX_SECONDS` / `CHAT_BUDGET_MAX_OUTPUT_TOKENS` / `CHAT_BUDGET_MAX_EVIDENCE` 覆盖 |
| 配置了真模型但不可用 | **不静默回退 stub**：直接 `run_failed(dependency_unavailable)`，避免误以为演示用的是真模型（契约 B8） |

---

## 7. 实际原始事件样本（脱敏）

以下为本地隔离库实测（stub 网关、`keyword` 检索、内容为课堂虚构语料），
`run_id` / `conversation_id` / `citation_id` 保留原格式、实际值已替换为占位：

```
id: 1
event: run_started
data: {"run_id": "<run>", "conversation_id": "<conv>", "budget": {"max_duration_seconds": 90, "max_output_tokens": 2048, "max_evidence": 8}}

id: 2
event: token
data: {"text": "根据 [E1"}

id: 3
event: token
data: {"text": "]：差旅报销"}

id: 4
event: token
data: {"text": "制度：普通员"}

id: 5
event: token
data: {"text": "工在一线城市"}

id: 6
event: token
data: {"text": "出差，住宿报"}

id: 7
event: token
data: {"text": "销上限为每天"}

id: 8
event: token
data: {"text": " 500 元"}

id: 9
event: token
data: {"text": "。。"}

id: 10
event: citation
data: {"citation_id": "<citation>", "evidence_rank": 1, "document_id": "44444444-4444-4444-8444-000000000001", "chunk_id": "77777777-7777-4777-8777-000000000001", "kb_id": "22222222-2222-4222-8222-000000000001", "title": "差旅报销制度", "document_version_id": "55555555-5555-4555-8555-000000000001", "document_name": "差旅报销制度", "start_offset": 0, "end_offset": 41, "quote_hash": "5664aa1a...", "source_position": "{\"char_start\": 0, \"char_end\": 41, \"section\": \"1. 住宿标准\"}"}

id: 11
event: run_completed
data: {"run_id": "<run>", "status": "completed", "usage": {"provider": "stub", "evidence_count": 1, "retrieval_ms": 23, "retrieval_mode": "keyword", "dropped_citations": 0, "output_chars": 44}, "message_id": "<message>"}
```

（样本中的 `。。` 是 stub 模板在原文已有句号后又补了一个，属桩的展示瑕疵，不影响协议。）

---

## 8. 已知缺口（不写成"已完成"）

| # | 缺口 | 影响 | 去向 |
|---|---|---|---|
| 1 | 无心跳、无 `Last-Event-ID` 续传 | 长连接中断后不能从断点续传，只能重发问题 | Day5+；前端需处理"重新提问" |
| 2 | 取消是进程内标志 | 多实例部署时跨实例取消失效 | 外置为 Redis/DB 标志，Day5+ |
| 3 | 预算检查发生在两个片段之间（SAFE-09 已于 2026-12-04 实现） | 模型卡在一次调用上不返回时，预算拦不住 | 接真实模型时在网关层加调用超时；当前 stub 不受影响 |
| 4 | 流式过程中引用校验失败无法"撤回"已发 token | 客户端会先看到部分文字，终态再整体替换为拒答 | 前端按终态渲染；文档已写明 |
| 5 | 真模型未接入 | `provider=stub`，回答是模板拼接 | 可选增强（契约 B8），不影响本次验收 |

---

## 9. 测试对应

| 编号 | 用例 | 验证点 |
|---|---|---|
| SSE-01 | `test_sse_normal_stream_events_and_single_terminal` | `run_started` 首、`id` 递增、终态唯一且最后、`citation.chunk_id` 正确 |
| SSE-02 | `test_sse_abstain_sends_fixed_message_without_citation`、`test_sse_gateway_failure_emits_run_failed` | 拒答固定文案；网关异常 → `run_failed` 且保留已生成文字 |
| SSE-03 | `test_cancel_stops_stream_and_persists_cancelled` | 直接驱动生成器取消 → `run_cancelled`；`GET /agent-runs` 为 cancelled |
| SSE-04 | `test_sse_completed_run_is_queryable` | 终态事件前已落库，事后可查 |
| 兼容 | `test_stream_true_without_accept_header_falls_back_to_json` | `stream=true` 但缺 `Accept` 时仍返回同步 JSON |

---

## 修订记录

| 版本 | 日期 | 说明 |
|---|---|---|
| v1.0 | 2026-12-04 | 首版：6 种事件、顺序与终态、前端分帧、取消四层与限制、错误处理、真实事件样本、5 条已知缺口 |
