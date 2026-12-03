"""Day03 问答管线（最小闭环）。

顺序：retrieve → gate（证据门控）→ generate（stub）→ citations 校验 → persist。

本轮范围：
- 只做同步 JSON，不做 SSE；
- 门控与引用复核的**规则本身**在 `app/services/evidence.py`（成员四 M4-1/M4-2/M4-3），
  本文件只负责按顺序调用并把结论落进运行记录；
- 引用编号只接受 `[E1]..[En]`，全部失效时整体降级为拒答。
"""

from __future__ import annotations

import os
import time

from psycopg import Connection

from app.auth.identity import Principal
from app.repositories import chat as chat_repo
from app.repositories import indexing
from app.services import evidence
from app.services.chat_gateway import ABSTAIN_MESSAGE, ChatGateway, get_gateway

_TOP_K = 5

# 问答链路的检索模式（M3-1）：keyword（默认，Day02 行为）/ trgm / fusion。
# ⚠️ 证据分数阈值 EVIDENCE_MIN_SCORE 与模式绑定：keyword 没有分数、trgm 在
# [0, 0.19]、fusion 在 [0.12, 0.63]。换模式必须重新校准（见 06 §4.2）。
_MODE_ENV = "CHAT_RETRIEVAL_MODE"
_MODES = ("keyword", "trgm", "fusion")


def retrieval_mode() -> str:
    """问答链路使用的检索模式；未配置或非法值一律回退 keyword（保持旧行为）。"""
    mode = (os.environ.get(_MODE_ENV) or "keyword").strip().lower()
    return mode if mode in _MODES else "keyword"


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


def _payload(run: dict, message: dict, citations: list[dict], usage: dict) -> dict:
    return {
        "run_id": run["id"],
        "status": run["status"],
        "message": {
            "id": message["id"],
            "content": message["content"],
            "citations": citations,
        },
        "usage": usage,
    }


def _abstain(
    conn: Connection,
    run: dict,
    conversation_id: str,
    usage: dict,
    gate_reason: str,
) -> dict:
    """统一拒答：固定文案、零引用、状态 abstained（SAFE-01/02）。"""
    message = chat_repo.create_message(
        conn,
        conversation_id,
        "assistant",
        ABSTAIN_MESSAGE,
        "abstained",
        run["id"],
    )
    usage = {**usage, "gate_reason": gate_reason}
    run = chat_repo.update_run(conn, run["id"], "abstained", usage=usage)
    return _payload(run, message, [], usage)


def answer(
    conn: Connection,
    principal: Principal,
    conversation: dict,
    content: str,
    gateway: ChatGateway | None = None,
) -> dict:
    gateway = gateway or get_gateway()
    started = time.perf_counter()

    run = chat_repo.create_run(conn, conversation["id"], principal.user_id)
    chat_repo.create_message(
        conn, conversation["id"], "user", content, "completed", run["id"]
    )

    mode = retrieval_mode()
    hits = _retrieve(conn, list(conversation["kb_ids"]), content, mode=mode)
    elapsed_ms = int((time.perf_counter() - started) * 1000)
    usage = {
        "evidence_count": len(hits),
        "retrieval_ms": elapsed_ms,
        "retrieval_mode": mode,
    }

    # 1. 证据门控：无候选 / 低分 / 关键事实缺失 → 不进入生成（SAFE-01/02）
    decision = evidence.gate(hits, content)
    if not decision.allowed:
        return _abstain(conn, run, conversation["id"], usage, decision.reason)

    # 2. 生成：证据以 [E1]..[En] 编号注入（stub 只拼文本，不做判断）
    text = gateway.generate(content, hits)

    # 3. 引用校验：越界编号、撤权、删除、旧版本、内容被替换 → 整条剔除
    check = evidence.validate_citations(conn, principal, hits, text)
    usage = {**usage, "dropped_citations": len(check.dropped)}
    if not check.citations:
        return _abstain(conn, run, conversation["id"], usage, "NO_VALID_CITATION")

    # 4. 落库：消息 + 引用（含 quote_hash）+ 运行终态
    message = chat_repo.create_message(
        conn, conversation["id"], "assistant", text, "completed", run["id"]
    )
    chat_repo.add_citations(conn, message["id"], check.citations)
    usage = {**usage, "output_chars": len(text)}
    run = chat_repo.update_run(conn, run["id"], "completed", usage=usage)
    return _payload(run, message, check.citations, usage)
