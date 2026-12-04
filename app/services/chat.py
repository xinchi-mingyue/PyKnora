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

import os
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass

from psycopg import Connection

from app import errors
from app.auth.identity import Principal
from app.repositories import chat as chat_repo
from app.repositories import indexing
from app.services import evidence
from app.services.chat_gateway import ABSTAIN_MESSAGE, ChatGateway, get_gateway

_TOP_K = 5

#: `run_started.budget` 是展示常量，没有强制力（SAFE-09 未实现，契约 B3）
BUDGET = {"max_duration_seconds": 90, "max_output_tokens": 2048, "max_evidence": 8}

# 问答链路的检索模式（M3-1）：keyword（默认，Day02 行为）/ trgm / fusion。
# ⚠️ 证据分数阈值 EVIDENCE_MIN_SCORE 与模式绑定：换模式必须重新校准（见 06 §4.2）。
_MODE_ENV = "CHAT_RETRIEVAL_MODE"
_MODES = ("keyword", "trgm", "fusion", "hybrid")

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


def _finish_run(
    conn: Connection,
    run_id: str,
    status: str,
    usage: dict,
    error_code: str | None = None,
) -> dict:
    return chat_repo.update_run(
        conn, run_id, status, error_code=error_code, usage=usage
    )


def stream_events(
    conn: Connection,
    *,
    conversation_id: str,
    content: str,
    principal: Principal,
    mode: str | None = None,
    gateway: ChatGateway | None = None,
) -> Iterator[RunEvent]:
    """执行一次可信问答，按真实发生顺序产出事件（契约 B2/B3/B4）。"""
    gateway = gateway or get_gateway()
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
    try:
        yield RunEvent(
            "run_started",
            {
                "run_id": run_id,
                "conversation_id": str(conversation_id),
                "budget": dict(BUDGET),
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
                conn, run_id, "failed", usage, error_code="dependency_unavailable"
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
        usage = {
            **usage,
            "evidence_count": len(hits),
            "retrieval_ms": elapsed_ms,
            "retrieval_mode": mode,
        }

        # 1. 证据门控：无候选 / 低分 / 关键事实缺失 → 不生成（契约 B4.5）
        decision = evidence.gate(hits, content)
        if not decision.allowed:
            usage = {**usage, "gate_reason": decision.reason}
            message = _persist_message(
                conn, str(conversation_id), run_id, ABSTAIN_MESSAGE, "abstained"
            )
            _finish_run(conn, run_id, "abstained", usage)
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

        # 2. 生成：每取一个 token 前检查取消标志（契约 B8）
        parts: list[str] = []
        cancelled = False
        failure: Exception | None = None
        try:
            for piece in gateway.iter_tokens(content, hits):
                if cancel_event.is_set():
                    cancelled = True
                    break
                parts.append(piece)
                yield RunEvent("token", {"text": piece})
        except Exception as exc:  # noqa: BLE001 - 网关异常保留已生成文字
            failure = exc

        text = "".join(parts)

        if cancelled:
            usage = {**usage, "output_chars": len(text)}
            message = _persist_message(
                conn, str(conversation_id), run_id, text, "cancelled"
            )
            _finish_run(conn, run_id, "cancelled", usage)
            conn.commit()
            yield RunEvent(
                "run_cancelled",
                {"run_id": run_id, "status": "cancelled", "message_id": message["id"]},
            )
            return

        if failure is not None:
            usage = {
                **usage,
                "output_chars": len(text),
                "error_code": "dependency_unavailable",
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
            }
            message = _persist_message(
                conn, str(conversation_id), run_id, ABSTAIN_MESSAGE, "abstained"
            )
            _finish_run(conn, run_id, "abstained", usage)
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
        usage = {**usage, "output_chars": len(text)}
        run = _finish_run(conn, run_id, "completed", usage)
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

    status = terminal.get("status", "failed")
    usage = dict(terminal.get("usage") or {})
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
