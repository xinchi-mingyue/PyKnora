"""Day03 问答管线（最小闭环）。

顺序：retrieve → gate（无命中即拒答）→ generate（stub）→ citations 校验 → persist。

本轮范围：
- 只做同步 JSON，不做 SSE；
- 门控先用"无命中即 abstain"；低分阈值与语义充分性由成员四补；
- 引用只接受 `[E1]..[En]`，落库前复核 KB 可读 / 文档未删 / 仍是当前版本。
"""

from __future__ import annotations

import hashlib
import json
import re
import time

from psycopg import Connection

from app.auth.identity import Principal
from app.repositories import chat as chat_repo
from app.repositories import indexing
from app.services.chat_gateway import ABSTAIN_MESSAGE, ChatGateway, get_gateway

_CITATION_RE = re.compile(r"\[E(\d+)\]")
_TOP_K = 5


def _position(raw) -> tuple[int, int]:
    if isinstance(raw, dict):
        return int(raw.get("char_start", 0)), int(raw.get("char_end", 0))
    try:
        data = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return 0, 0
    return int(data.get("char_start", 0)), int(data.get("char_end", 0))


def _retrieve(conn: Connection, kb_ids: list[str], query: str) -> list[dict]:
    """在会话绑定的 KB 集合内检索；每个 KB 仍按"当前代次 + 当前版本"限定。"""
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
        chunks = indexing.search_chunks(conn, generation_id, version_ids, query, _TOP_K)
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
                }
            )
    return hits[:_TOP_K]


def _valid_citation(conn: Connection, hit: dict) -> dict | None:
    """落库前复核：KB 可读、文档未删、仍是当前版本。"""
    ctx = indexing.get_chunk_context(conn, hit["chunk_id"])
    if ctx is None or ctx["deleted_at"] is not None:
        return None
    if ctx["version_id"] != hit["document_version_id"]:
        return None
    if ctx["workspace_id"] != hit["workspace_id"]:
        return None
    start, end = _position(hit["source_position"])
    return {
        "chunk_id": hit["chunk_id"],
        "document_version_id": hit["document_version_id"],
        "document_name": hit["document_name"],
        "start_offset": start,
        "end_offset": end,
        "quote_hash": hashlib.sha256(hit["content"].encode("utf-8")).hexdigest(),
        "source_position": hit["source_position"],
    }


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

    hits = _retrieve(conn, list(conversation["kb_ids"]), content)
    elapsed_ms = int((time.perf_counter() - started) * 1000)

    if not hits:
        message = chat_repo.create_message(
            conn,
            conversation["id"],
            "assistant",
            ABSTAIN_MESSAGE,
            "abstained",
            run["id"],
        )
        run = chat_repo.update_run(
            conn,
            run["id"],
            "abstained",
            usage={"evidence_count": 0, "retrieval_ms": elapsed_ms},
        )
        return _payload(
            run, message, [], {"evidence_count": 0, "retrieval_ms": elapsed_ms}
        )

    text = gateway.generate(content, hits)
    by_index = {index: hit for index, hit in enumerate(hits, start=1)}
    citations: list[dict] = []
    seen: set[int] = set()
    for raw in _CITATION_RE.findall(text):
        index = int(raw)
        if index in seen or index not in by_index:
            continue
        seen.add(index)
        citation = _valid_citation(conn, by_index[index])
        if citation is not None:
            citations.append(citation)

    # 模型引用了不存在的编号，或全部引用都失效 → 整体降级为拒答
    if not citations:
        message = chat_repo.create_message(
            conn,
            conversation["id"],
            "assistant",
            ABSTAIN_MESSAGE,
            "abstained",
            run["id"],
        )
        run = chat_repo.update_run(
            conn,
            run["id"],
            "abstained",
            usage={"evidence_count": len(hits), "retrieval_ms": elapsed_ms},
        )
        return _payload(
            run, message, [], {"evidence_count": len(hits), "retrieval_ms": elapsed_ms}
        )

    message = chat_repo.create_message(
        conn, conversation["id"], "assistant", text, "completed", run["id"]
    )
    chat_repo.add_citations(conn, message["id"], citations)
    usage = {
        "evidence_count": len(hits),
        "retrieval_ms": elapsed_ms,
        "output_chars": len(text),
    }
    run = chat_repo.update_run(conn, run["id"], "completed", usage=usage)
    return _payload(run, message, citations, usage)
