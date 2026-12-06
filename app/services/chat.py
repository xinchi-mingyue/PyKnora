"""Day04 问答管线：同一事件流，两种消费方式（SSE / 同步 JSON）。

顺序（契约 B4）：create_run → retrieve → gate → generate(iter_tokens) → citations 校验 → persist → 终态事件。

关键约束：
- **事件流是唯一事实来源**：`answer()`（同步入口）只是消费 `stream_events()` 再组装 JSON，
  不存在"流式一套、非流式另一套"。
- 终态事件（run_completed / run_failed / run_cancelled）恰好一个且最后发出；
  发终态之前结果必须已落库（断网后 `GET /agent-runs/{run_id}` 仍能查到）。
- 证据门控在生成之前；拒答只发一条固定文案 token + `run_completed(status=abstained)`。
- 检索到的证据本身不进事件流，`citation` 只带定位字段。
- 取消是进程内 `threading.Event`（契约 B7）：跨实例失效是已知限制，写进 `02` 文档。
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass

from psycopg import Connection

from app import errors
from app.auth.identity import Principal
from app.logging_setup import request_id_var
from app.repositories import chat as chat_repo
from app.repositories import indexing
from app.services import evidence
from app.services.chat_gateway import ABSTAIN_MESSAGE, ChatGateway, get_gateway

logger = logging.getLogger(__name__)

_TOP_K = 5

#: 历史消息里，引用了已删除文档的回答对外显示的固定文案（见 conversations.py 的
#: `_withdraw_answers_of_deleted_documents`）。库里的原文不动。
WITHDRAWN_MESSAGE = "原文档已删除，这条回答不再可用。"

# 问答链路的检索模式（M3-1）：keyword（默认，Day02 行为）/ trgm / fusion。
# ⚠️ 证据分数阈值 EVIDENCE_MIN_SCORE 与模式绑定：换模式必须重新校准（见 06 §4.2）。
_MODE_ENV = "CHAT_RETRIEVAL_MODE"
_MODES = ("keyword", "trgm", "fusion", "hybrid")


# ---------------------------------------------------------------- 执行预算（SAFE-09）
#
# FR-008 要求"执行上限"。在此之前 `run_started.budget` 只是发给客户端看的常量，
# 生成循环里除了取消标志什么都不查：模型一旦停不下来，这一次运行就没有尽头。
#
# 三个上限各自的处理：
#   max_duration_seconds  两个片段之间检查，超时即停，已生成文字保留 → timed_out
#   max_output_tokens     同上，按"取到的片段数"计（不估算真实 token 数）
#   max_evidence          超出的证据直接不进生成，不算失败——证据在检索后、生成前就定了
#
# 已知限制（如实登记）：检查发生在两次取片段**之间**。如果模型卡在一次调用上不返回，
# 这里拦不住——那是网关层的超时职责。当前生成层是本地 stub，不受影响。
#
# 环境变量可覆盖默认值（CHAT_BUDGET_MAX_SECONDS / _MAX_OUTPUT_TOKENS / _MAX_EVIDENCE），
# 只用于演示和排查；**不要写进跑 pytest 的 .env**，理由同 CHAT_RETRIEVAL_MODE。


@dataclass(frozen=True)
class RunBudget:
    max_duration_seconds: float = 90
    max_output_tokens: int = 2048
    max_evidence: int = 8

    @classmethod
    def from_env(cls) -> RunBudget:
        def _read(name: str, default: float) -> float:
            raw = (os.environ.get(name) or "").strip()
            if not raw:
                return default
            try:
                value = float(raw)
            except ValueError:
                return default
            # 0 或负数等于"关掉这个上限"，那是事故的来源，不是功能：一律回退默认值
            return value if value > 0 else default

        return cls(
            max_duration_seconds=_read("CHAT_BUDGET_MAX_SECONDS", 90),
            max_output_tokens=int(_read("CHAT_BUDGET_MAX_OUTPUT_TOKENS", 2048)),
            max_evidence=int(_read("CHAT_BUDGET_MAX_EVIDENCE", 8)),
        )

    def as_dict(self) -> dict:
        return {
            "max_duration_seconds": self.max_duration_seconds,
            "max_output_tokens": self.max_output_tokens,
            "max_evidence": self.max_evidence,
        }


#: 默认预算（契约 B3 的三个数）。每次运行用 `RunBudget.from_env()` 现取，测试可直接传参覆盖。
BUDGET = RunBudget().as_dict()

# 取消标志（契约 B7/B8）：进程内、跨线程可见；跨实例失效。
_CANCELS: dict[str, threading.Event] = {}
_CANCEL_BEFORE_START: set[str] = set()


def retrieval_mode() -> str:
    """问答链路使用的检索模式；未配置或非法值一律回退 keyword（保持旧行为）。"""
    mode = (os.environ.get(_MODE_ENV) or "keyword").strip().lower()
    return mode if mode in _MODES else "keyword"


def request_cancel(run_id: str) -> None:
    """给正在生成的事件流打取消标志；run 还没注册时先记住，启动时立刻生效。"""
    event = _CANCELS.get(str(run_id))
    if event is not None:
        event.set()
    else:
        _CANCEL_BEFORE_START.add(str(run_id))


def _register_cancel(run_id: str) -> threading.Event:
    event = threading.Event()
    _CANCELS[str(run_id)] = event
    if str(run_id) in _CANCEL_BEFORE_START:
        _CANCEL_BEFORE_START.discard(str(run_id))
        event.set()
    return event


def _release_cancel(run_id: str) -> None:
    _CANCELS.pop(str(run_id), None)


@dataclass(frozen=True)
class RunEvent:
    """一条 SSE 事件；`data` 会被序列化成单行 JSON。"""

    type: str
    data: dict


def _retrieve(
    conn: Connection, kb_ids: list[str], query: str, mode: str | None = None
) -> list[dict]:
    """在会话绑定的 KB 集合内检索；每个 KB 仍按"当前代次 + 当前版本"限定。"""
    mode = mode or retrieval_mode()
    hits: list[dict] = []
    for kid in kb_ids:
        scope = indexing.get_searchable_scope(conn, kid)
        if scope is None or scope["kb_deleted_at"] is not None:
            continue
        generation_id = scope["active_generation_id"]
        if generation_id is None:
            continue
        docs = indexing.list_searchable_documents(conn, kid)
        version_ids = [version_id for _, version_id, _ in docs]
        if not version_ids:
            continue
        name_by_version = {
            version_id: (doc_id, name) for doc_id, version_id, name in docs
        }
        chunks = indexing.search_chunks(
            conn, generation_id, version_ids, query, _TOP_K, mode=mode
        )
        for chunk in chunks:
            doc_id, name = name_by_version[chunk.document_version_id]
            hits.append(
                {
                    "kb_id": kid,
                    "workspace_id": scope["workspace_id"],
                    "chunk_id": chunk.id,
                    "document_id": doc_id,
                    "document_version_id": chunk.document_version_id,
                    "document_name": name,
                    "content": chunk.content,
                    "source_position": chunk.source_position,
                    # M3-1：keyword 模式为 None，trgm/fusion 为实数；
                    # 门控的 LOW_SCORE 分支只在这种"有分"的情况下生效。
                    "score": chunk.score,
                }
            )
    return hits[:_TOP_K]


def _citation_payload(rank: int, hit: dict, citation: dict, citation_id: str) -> dict:
    """`citation` 事件的 data；必填字段见契约 B3，额外字段供同步模式复用。"""
    return {
        "citation_id": citation_id,
        "evidence_rank": rank,
        "document_id": citation["document_id"],
        "chunk_id": citation["chunk_id"],
        "kb_id": hit["kb_id"],
        "title": citation["document_name"],
        # 以下为同步响应复用字段，不影响 SSE 消费方
        "document_version_id": citation["document_version_id"],
        "document_name": citation["document_name"],
        "start_offset": citation["start_offset"],
        "end_offset": citation["end_offset"],
        "quote_hash": citation["quote_hash"],
        "source_position": citation["source_position"],
    }


def _persist_message(
    conn: Connection,
    conversation_id: str,
    run_id: str,
    content: str,
    status: str,
) -> dict:
    return chat_repo.create_message(
        conn, conversation_id, "assistant", content, status, run_id
    )


def _begin_clock(started_at: float | None) -> float:
    """确定本次运行的计时起点。

    `perf_counter()` 在各进程的起点不同，跨进程传进来的值不可比。所以只接受
    "过去 5 分钟之内"的值，超出范围一律退回当前时刻——宁可少算前面一小段，
    也不要让 total_ms 变成一个荒谬的大数、把整张统计表带偏。
    """
    now = time.perf_counter()
    if started_at is not None and 0 <= now - started_at < 300:
        return started_at
    return now


def _finish_run(
    conn: Connection,
    run_id: str,
    status: str,
    usage: dict,
    error_code: str | None = None,
    *,
    t_begin: float | None = None,
) -> dict:
    """落库终态，并打一行带 request_id 的 run 日志。

    `total_ms` 在这里统一算，而不是六个终态分支各算一次：这里是所有出口的
    汇合点，放在别处漏掉任何一条，"总耗时"的统计就会永久缺一块。

    `usage` 是**原地写入**：调用方之后 yield 的 `run_completed` 带的是同一个
    dict 引用，事件流里也就自然带上了 total_ms，不必再复制一次。
    """
    if t_begin is not None:
        usage["total_ms"] = int((time.perf_counter() - t_begin) * 1000)

    run = chat_repo.update_run(conn, run_id, status, error_code=error_code, usage=usage)
    logger.info(
        "run status=%s run_id=%s ttft_ms=%s generation_ms=%s total_ms=%s "
        "retrieval_ms=%s mode=%s gate_reason=%s evidence=%s",
        status,
        run_id,
        usage.get("ttft_ms"),
        usage.get("generation_ms"),
        usage.get("total_ms"),
        usage.get("retrieval_ms"),
        usage.get("retrieval_mode"),
        usage.get("gate_reason"),
        usage.get("evidence_count"),
    )
    return run


def stream_events(
    conn: Connection,
    *,
    conversation_id: str,
    content: str,
    principal: Principal,
    mode: str | None = None,
    gateway: ChatGateway | None = None,
    budget: RunBudget | None = None,
    started_at: float | None = None,
    request_id: str | None = None,
) -> Iterator[RunEvent]:
    """执行一次可信问答，按真实发生顺序产出事件（契约 B2/B3/B4）。

    `budget` 不传时读环境变量（默认 90 秒 / 2048 片段 / 8 条证据）。

    `started_at` 是 HTTP 请求进入时的 `perf_counter()`，由中间件经
    `request.state.request_started_at` 传下来。不传则从本函数开始算——
    TTFT 的起点因此可以选：端到端（含鉴权/建运行）或仅服务端管线。

    `request_id` 用于 SSE：生成器在响应返回后才迭代，中间件的 ContextVar
    此刻未必还在，显式再设一次，流式过程中的日志才带得上同一条 ID。
    """
    if request_id:
        request_id_var.set(request_id)

    t_begin = _begin_clock(started_at)
    gateway = gateway or get_gateway()
    budget = budget or RunBudget.from_env()
    conversation = chat_repo.get_conversation(conn, str(conversation_id))
    if conversation is None:
        raise errors.not_found("会话不存在")

    mode = mode or retrieval_mode()
    run = chat_repo.create_run(conn, str(conversation_id), principal.user_id)
    run_id = run["id"]
    cancel_event = _register_cancel(run_id)
    chat_repo.create_message(
        conn, str(conversation_id), "user", content, "completed", run_id
    )

    usage: dict = {"provider": getattr(gateway, "name", "stub")}
    # 时长从运行开始算，包含检索：一次运行的总时长有上限，不只是"生成"有上限
    deadline = time.perf_counter() + budget.max_duration_seconds
    try:
        yield RunEvent(
            "run_started",
            {
                "run_id": run_id,
                "conversation_id": str(conversation_id),
                "budget": budget.as_dict(),
            },
        )

        started = time.perf_counter()
        try:
            hits = _retrieve(conn, list(conversation["kb_ids"]), content, mode=mode)
        except Exception:  # noqa: BLE001 - 检索/DB 异常统一转 run_failed
            # 检索/数据库异常：同样要给客户端一个明确终态（契约 B6）
            usage = {**usage, "error_code": "dependency_unavailable"}
            message = _persist_message(conn, str(conversation_id), run_id, "", "failed")
            _finish_run(
                conn,
                run_id,
                "failed",
                usage,
                error_code="dependency_unavailable",
                t_begin=t_begin,
            )
            conn.commit()
            yield RunEvent(
                "run_failed",
                {
                    "run_id": run_id,
                    "error": {
                        "code": "dependency_unavailable",
                        "message": "检索服务不可用，请稍后重试",
                        "retryable": True,
                    },
                    "message_id": message["id"],
                },
            )
            return

        elapsed_ms = int((time.perf_counter() - started) * 1000)
        # 证据数上限：超出的证据不进生成。记录丢了多少条，否则"答得比平时短"查不出原因
        kept_hits = hits[: budget.max_evidence]
        usage = {
            **usage,
            "evidence_count": len(kept_hits),
            "evidence_dropped": len(hits) - len(kept_hits),
            "retrieval_ms": elapsed_ms,
            "retrieval_mode": mode,
        }
        hits = kept_hits

        # 1. 证据门控：无候选 / 低分 / 关键事实缺失 → 不生成（契约 B4.5）
        decision = evidence.gate(hits, content)
        if not decision.allowed:
            usage = {
                **usage,
                "gate_reason": decision.reason,
                # 拒答也记 TTFT：用户等的是"屏幕上出字"，固定文案同样是首段输出。
                # 不记的话，"没有证据的问题"这一类就永远没有 ttft 数据，统计时缺一半样本。
                "ttft_ms": int((time.perf_counter() - t_begin) * 1000),
            }
            message = _persist_message(
                conn, str(conversation_id), run_id, ABSTAIN_MESSAGE, "abstained"
            )
            _finish_run(conn, run_id, "abstained", usage, t_begin=t_begin)
            conn.commit()
            yield RunEvent("token", {"text": ABSTAIN_MESSAGE})
            yield RunEvent(
                "run_completed",
                {
                    "run_id": run_id,
                    "status": "abstained",
                    "usage": usage,
                    "message_id": message["id"],
                },
            )
            return

        # 2. 生成：每取一个片段前依次检查 取消 → 时长 → 输出量（契约 B8 / SAFE-09）
        #    取消排第一：用户明确要求停下时，即使同时超了预算，也按"已取消"记录
        parts: list[str] = []
        cancelled = False
        exceeded: str | None = None  # 触发的上限：duration / output_tokens
        failure: Exception | None = None
        # 首个片段的时刻 = TTFT 的终点。判定放在"取到片段"这一刻而不是 yield
        # 之后：yield 会把控制权交给消费者，那之后的时间属于网络与客户端。
        first_piece_at: float | None = None
        try:
            for piece in gateway.iter_tokens(content, hits):
                if cancel_event.is_set():
                    cancelled = True
                    break
                if time.perf_counter() > deadline:
                    exceeded = "duration"
                    break
                if len(parts) >= budget.max_output_tokens:
                    exceeded = "output_tokens"
                    break
                if first_piece_at is None:
                    first_piece_at = time.perf_counter()
                parts.append(piece)
                yield RunEvent("token", {"text": piece})
        except Exception as exc:  # noqa: BLE001 - 网关异常保留已生成文字
            failure = exc

        text = "".join(parts)
        generated_end = time.perf_counter()

        # 三个耗时的关系：total = ttft + generation + 收尾（校验/落库/发事件）。
        # 没有产出任何片段时（首片段前就取消或失败）不写这两个键，而不是写 0——
        # 0 会被平均值算成"极快"，缺失才是事实。
        timings: dict = {}
        if first_piece_at is not None:
            timings = {
                "ttft_ms": int((first_piece_at - t_begin) * 1000),
                "generation_ms": int((generated_end - first_piece_at) * 1000),
            }

        if cancelled:
            usage = {**usage, "output_chars": len(text), **timings}
            message = _persist_message(
                conn, str(conversation_id), run_id, text, "cancelled"
            )
            _finish_run(conn, run_id, "cancelled", usage, t_begin=t_begin)
            conn.commit()
            yield RunEvent(
                "run_cancelled",
                {"run_id": run_id, "status": "cancelled", "message_id": message["id"]},
            )
            return

        if exceeded is not None:
            # 超出预算：已生成文字保留并落库，终态仍是"恰好一次"（契约 B6）。
            # 六种事件里没有"超时"事件，所以复用 run_failed；数据库状态用 timed_out。
            # retryable=False：同样的输入再跑一次多半还是超，让用户换问法或缩小范围
            usage = {
                **usage,
                "output_chars": len(text),
                "error_code": "budget_exceeded",
                "budget_exceeded": exceeded,
                **timings,
            }
            message = _persist_message(
                conn, str(conversation_id), run_id, text, "timed_out"
            )
            _finish_run(
                conn,
                run_id,
                "timed_out",
                usage,
                error_code="budget_exceeded",
                t_begin=t_begin,
            )
            conn.commit()
            yield RunEvent(
                "run_failed",
                {
                    "run_id": run_id,
                    "error": {
                        "code": "budget_exceeded",
                        "message": (
                            "回答超出时长上限，已停止"
                            if exceeded == "duration"
                            else "回答超出长度上限，已停止"
                        ),
                        "retryable": False,
                        "limit": exceeded,
                    },
                    "usage": usage,  # 同步入口靠它回传 error_code / budget_exceeded
                    "message_id": message["id"],
                },
            )
            return

        if failure is not None:
            usage = {
                **usage,
                "output_chars": len(text),
                "error_code": "dependency_unavailable",
                **timings,
            }
            message = _persist_message(
                conn, str(conversation_id), run_id, text, "failed"
            )
            _finish_run(
                conn,
                run_id,
                "failed",
                usage,
                error_code="dependency_unavailable",
                t_begin=t_begin,
            )
            conn.commit()
            yield RunEvent(
                "run_failed",
                {
                    "run_id": run_id,
                    "error": {
                        "code": "dependency_unavailable",
                        "message": "生成服务不可用，请稍后重试",
                        "retryable": True,
                    },
                    "message_id": message["id"],
                },
            )
            return

        # 3. 空回答 / 引用全部失效 → 整体降级为 abstained（契约 B6）
        check = evidence.validate_citations(conn, principal, hits, text)
        usage = {**usage, "dropped_citations": len(check.dropped)}
        if not text.strip() or not check.citations:
            usage = {
                **usage,
                "gate_reason": "NO_VALID_CITATION",
                "output_chars": len(text),
                # 文字已经生成过，用户早就看到首段了 —— 沿用生成时的 TTFT，
                # 不在这里重新计时，否则"拒答"会显得比"回答"还慢。
                **timings,
            }
            message = _persist_message(
                conn, str(conversation_id), run_id, ABSTAIN_MESSAGE, "abstained"
            )
            _finish_run(conn, run_id, "abstained", usage, t_begin=t_begin)
            conn.commit()
            yield RunEvent("token", {"text": ABSTAIN_MESSAGE})
            yield RunEvent(
                "run_completed",
                {
                    "run_id": run_id,
                    "status": "abstained",
                    "usage": usage,
                    "message_id": message["id"],
                },
            )
            return

        # 4. 落库：助手消息 + 引用，再发 citation / 终态（契约 B4.7）
        message = _persist_message(
            conn, str(conversation_id), run_id, text, "completed"
        )
        chat_repo.add_citations(conn, message["id"], check.citations)
        stored = chat_repo.get_citations(conn, message["id"])
        usage = {**usage, "output_chars": len(text), **timings}
        run = _finish_run(conn, run_id, "completed", usage, t_begin=t_begin)
        conn.commit()  # 终态事件发出前必须已落库（断网后仍可查）

        hit_by_chunk = {hit["chunk_id"]: hit for hit in hits}
        for rank, (citation, row) in enumerate(zip(check.citations, stored), start=1):
            hit = hit_by_chunk[citation["chunk_id"]]
            yield RunEvent(
                "citation",
                _citation_payload(rank, hit, citation, row["citation_id"]),
            )

        yield RunEvent(
            "run_completed",
            {
                "run_id": run["id"],
                "status": "completed",
                "usage": usage,
                "message_id": message["id"],
            },
        )
    finally:
        _release_cancel(run_id)


def answer(
    conn: Connection,
    principal: Principal,
    conversation: dict,
    content: str,
    gateway: ChatGateway | None = None,
    *,
    started_at: float | None = None,
    request_id: str | None = None,
) -> dict:
    """同步入口：消费同一个事件流，组装成 Day03 的 JSON 形状（契约 B1/B7）。"""
    parts: list[str] = []
    citations: list[dict] = []
    terminal: dict = {}
    run_id = ""

    for event in stream_events(
        conn,
        conversation_id=conversation["id"],
        content=content,
        principal=principal,
        gateway=gateway,
        started_at=started_at,
        request_id=request_id,
    ):
        if event.type == "token":
            parts.append(event.data["text"])
        elif event.type == "citation":
            citations.append(
                {
                    "chunk_id": event.data["chunk_id"],
                    "document_id": event.data["document_id"],
                    "document_version_id": event.data["document_version_id"],
                    "document_name": event.data["document_name"],
                    "start_offset": event.data["start_offset"],
                    "end_offset": event.data["end_offset"],
                    "quote_hash": event.data["quote_hash"],
                    "source_position": event.data["source_position"],
                }
            )
        elif event.type in ("run_completed", "run_failed", "run_cancelled"):
            terminal = event.data
            run_id = event.data["run_id"]

    # `run_failed` 事件本身不带 status：超预算对应的运行状态是 timed_out，其余是 failed
    error = terminal.get("error") or {}
    status = terminal.get("status")
    if status is None:
        status = "timed_out" if error.get("code") == "budget_exceeded" else "failed"
    usage = dict(terminal.get("usage") or {})
    if error and "error_code" not in usage:
        usage["error_code"] = error.get("code")
    # 拒答时同步正文必须是固定文案（契约 B5）；流式已发出的 token 无法回收，
    # 但终态 status=abstained + citations=[] 已足以让客户端整体替换展示内容。
    if status == "abstained":
        content = ABSTAIN_MESSAGE
        citations = []
    else:
        content = "".join(parts)
    return {
        "run_id": run_id,
        "status": status,
        "message": {
            "id": terminal.get("message_id"),
            "content": content,
            "citations": citations,
        },
        "usage": usage,
    }
