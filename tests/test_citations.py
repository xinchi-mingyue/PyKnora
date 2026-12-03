"""引用可信 CIT-01～CIT-04（成员四 M4-2 / M4-3）。

对应 Day03 硬门槛 3：「不接受模型编造的引用标识，原文访问必须重新授权」。

两条线：

1. **管线内（落库前）**：`[E#]` 越界丢弃；撤权 / 文档删除 / 已是旧版本 /
   正文被替换 → 整条剔除；全部被剔除时整体降级为 `abstained`。
2. **读取时**：`verify_stored_citation` 重新鉴权 + 复核 `quote_hash`，
   任一项不符按 404 处理（不带出标题和正文）。

数据库变更一律在**未提交事务**里做，fixture 结束整体回滚——
共享库里的固定夹具数据不会被这些用例改坏。
"""

import hashlib

import psycopg
import pytest
from fastapi import HTTPException

from app.auth.identity import Principal
from app.services import chat as chat_service
from app.services import evidence
from tests.conftest import _dsn


def _connect():
    try:
        return psycopg.connect(_dsn(), connect_timeout=3)
    except Exception as exc:  # 数据库没起：跳过而不是失败，但报告里看得见
        pytest.skip(f"数据库不可用，引用用例跳过：{type(exc).__name__}: {exc}")


@pytest.fixture
def conn():
    """一个未提交的连接：用例结束整体回滚。"""
    c = _connect()
    try:
        yield c
    finally:
        c.rollback()
        c.close()


def _principal(ids) -> Principal:
    return Principal(user_id=ids["user_a"])


def _chunk_hit(conn, ids, **overrides) -> dict:
    """按 fixture 里真实的 chunk_a 造一条检索候选（内容/版本/归属都查库）。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT ic.content,
                   ic.source_position,
                   ic.document_version_id::text,
                   dv.document_id::text,
                   d.workspace_id::text,
                   d.logical_name
              FROM indexed_chunks ic
              JOIN document_versions dv ON dv.id = ic.document_version_id
              JOIN documents d          ON d.id  = dv.document_id
             WHERE ic.id = %s::uuid
            """,
            (ids["chunk_a"],),
        )
        content, position, version_id, doc_id, ws_id, name = cur.fetchone()

    hit = {
        "kb_id": ids["kb_a"],
        "workspace_id": ws_id,
        "chunk_id": ids["chunk_a"],
        "document_id": doc_id,
        "document_version_id": version_id,
        "document_name": name,
        "content": content,
        "source_position": position,
    }
    hit.update(overrides)
    return hit


# ---------------------------------------------------------------- 正常路径


def test_citation_record_has_quote_hash_and_offsets(conn, ids):
    """落库记录必须带位置和正文哈希，而不是让模型自报一个 URL。"""
    text = "根据 [E1]：员工出差住宿上限为每晚 500 元。"
    check = evidence.validate_citations(
        conn, _principal(ids), [_chunk_hit(conn, ids)], text
    )

    assert len(check.citations) == 1
    citation = check.citations[0]
    with conn.cursor() as cur:
        cur.execute(
            "SELECT content FROM indexed_chunks WHERE id = %s::uuid",
            (ids["chunk_a"],),
        )
        content = cur.fetchone()[0]

    assert citation["quote_hash"] == hashlib.sha256(content.encode("utf-8")).hexdigest()
    assert (citation["start_offset"], citation["end_offset"]) == (0, 41)
    assert citation["document_version_id"] == ids["ver_a"]


def test_duplicate_markers_only_count_once(conn, ids):
    check = evidence.validate_citations(
        conn, _principal(ids), [_chunk_hit(conn, ids)], "见 [E1]，另见 [E1]。"
    )
    assert len(check.citations) == 1


# ---------------------------------------------------------------- CIT-01 越界编号


def test_cit01_out_of_range_marker_is_dropped(conn, ids):
    check = evidence.validate_citations(
        conn, _principal(ids), [_chunk_hit(conn, ids)], "根据 [E9]：这是编造的引用。"
    )
    assert check.citations == []
    assert check.dropped == [{"index": 9, "reason": "OUT_OF_RANGE"}]


def test_cit01_e2e_out_of_range_abstains(client, tokens, ids, conn, monkeypatch):
    """stub 故意输出 `[E9]`：整条回答降级为 abstained，且不落任何引用。"""
    hit = _chunk_hit(conn, ids)
    monkeypatch.setattr(chat_service, "_retrieve", lambda *args, **kwargs: [hit])
    monkeypatch.setenv("STUB_CITATION", "E9")

    conversation = client.post(
        f"/workspaces/{ids['wa']}/conversations",
        headers={"Authorization": tokens["user_a"]},
        json={"kb_ids": [ids["kb_a"]]},
    ).json()
    response = client.post(
        f"/conversations/{conversation['id']}/messages",
        headers={"Authorization": tokens["user_a"]},
        json={"content": "住宿报销上限是多少元？"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "abstained"
    assert body["message"]["citations"] == []
    assert body["usage"]["gate_reason"] == "NO_VALID_CITATION"
    assert body["usage"]["dropped_citations"] == 1


def test_e2e_valid_citation_is_persisted(client, tokens, ids, conn, monkeypatch):
    """正常引用：`[E1]` 命中真实片段 → 落库，并能从消息列表读回。"""
    hit = _chunk_hit(conn, ids)
    monkeypatch.setattr(chat_service, "_retrieve", lambda *args, **kwargs: [hit])
    monkeypatch.delenv("STUB_CITATION", raising=False)

    conversation = client.post(
        f"/workspaces/{ids['wa']}/conversations",
        headers={"Authorization": tokens["user_a"]},
        json={"kb_ids": [ids["kb_a"]]},
    ).json()
    response = client.post(
        f"/conversations/{conversation['id']}/messages",
        headers={"Authorization": tokens["user_a"]},
        json={"content": "住宿报销上限是多少元？"},
    )

    body = response.json()
    assert body["status"] == "completed", body
    citations = body["message"]["citations"]
    assert len(citations) == 1
    assert citations[0]["chunk_id"] == ids["chunk_a"]

    messages = client.get(
        f"/conversations/{conversation['id']}/messages",
        headers={"Authorization": tokens["user_a"]},
    ).json()["items"]
    assistant = next(m for m in messages if m["role"] == "assistant")
    assert assistant["citations"][0]["quote_hash"] == citations[0]["quote_hash"]


# ---------------------------------------------------------------- CIT-02 撤权


def test_cit02_revoked_membership_drops_citation(conn, ids):
    """成员被撤权后，同一片段不能再变成引用（按当前 memberships 复核）。"""
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM memberships WHERE user_id = %s::uuid AND workspace_id = %s::uuid",
            (ids["user_a"], ids["wa"]),
        )

    check = evidence.validate_citations(
        conn, _principal(ids), [_chunk_hit(conn, ids)], "根据 [E1]。"
    )
    assert check.citations == []
    assert check.dropped == [{"index": 1, "reason": "FORBIDDEN"}]


# ---------------------------------------------------------------- CIT-03 删除


def test_cit03_deleted_document_drops_citation(conn, ids):
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE documents SET deleted_at = now() WHERE id = %s::uuid",
            (ids["doc_a"],),
        )

    check = evidence.validate_citations(
        conn, _principal(ids), [_chunk_hit(conn, ids)], "根据 [E1]。"
    )
    assert check.citations == []
    assert check.dropped == [{"index": 1, "reason": "DOCUMENT_DELETED"}]


# ---------------------------------------------------------------- CIT-04 旧版本


def test_cit04_stale_version_drops_citation(conn, ids):
    """活动版本指针切换后，指向旧版本的引用必须失效。"""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE documents SET current_version_id = NULL WHERE id = %s::uuid",
            (ids["doc_a"],),
        )

    check = evidence.validate_citations(
        conn, _principal(ids), [_chunk_hit(conn, ids)], "根据 [E1]。"
    )
    assert check.citations == []
    assert check.dropped == [{"index": 1, "reason": "STALE_VERSION"}]


def test_cit04b_content_changed_between_retrieval_and_persist(conn, ids):
    """检索看到的正文和落库前读到的正文不一致 → 不能引用（防替换）。"""
    hit = _chunk_hit(conn, ids, content="（被替换过的正文）")
    check = evidence.validate_citations(conn, _principal(ids), [hit], "根据 [E1]。")
    assert check.citations == []
    assert check.dropped == [{"index": 1, "reason": "CONTENT_CHANGED"}]


# ---------------------------------------------------------------- 读取时复核


def test_open_citation_rechecks_quote_hash(conn, ids):
    """片段正文被改：旧引用打不开，且 404 文案不带出任何内容。"""
    hit = _chunk_hit(conn, ids)
    citation = evidence.validate_citations(conn, _principal(ids), [hit], "根据 [E1]。")
    stored = citation.citations[0]

    with conn.cursor() as cur:
        cur.execute(
            "UPDATE indexed_chunks SET content = content || '（被追加）' "
            "WHERE id = %s::uuid",
            (ids["chunk_a"],),
        )

    with pytest.raises(HTTPException) as excinfo:
        evidence.verify_stored_citation(
            conn,
            _principal(ids),
            stored["chunk_id"],
            stored["document_version_id"],
            stored["quote_hash"],
        )
    assert excinfo.value.status_code == 404
    assert "被追加" not in str(excinfo.value.detail)


def test_open_citation_happy_path_returns_content(conn, ids):
    hit = _chunk_hit(conn, ids)
    stored = evidence.validate_citations(
        conn, _principal(ids), [hit], "根据 [E1]。"
    ).citations[0]

    opened = evidence.verify_stored_citation(
        conn,
        _principal(ids),
        stored["chunk_id"],
        stored["document_version_id"],
        stored["quote_hash"],
    )
    assert opened["chunk_id"] == ids["chunk_a"]
    assert opened["content"] == hit["content"]


# ---------------------------------------------------------------- 读取端点（HTTP）
#
# 端点走的是应用自己的连接，所以这些用例必须**提交**变更，并在 finally 里恢复。
# 每条都断言 404 响应不带正文/标题（不泄露受限内容）。


def _exec(sql: str, params: tuple = ()) -> list:
    """执行一条 DDL/DML；只有 SELECT 才取结果（UPDATE/DELETE 没有结果集）。"""
    with psycopg.connect(_dsn(), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return list(cur.fetchall()) if cur.description is not None else []


def _chunk_text(ids) -> str:
    return _exec(
        "SELECT content FROM indexed_chunks WHERE id = %s::uuid", (ids["chunk_a"],)
    )[0][0]


def _seed_citation(ids, quote_hash: str) -> str:
    """造一条已落库引用（会话 → 消息 → 引用），返回 conversation_id 便于清理。"""
    with psycopg.connect(_dsn(), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "INSERT INTO conversations (workspace_id, user_id, kb_ids) "
            "VALUES (%s::uuid, %s::uuid, ARRAY[%s::uuid]) RETURNING id::text",
            (ids["wa"], ids["user_a"], ids["kb_a"]),
        )
        conversation_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO messages (conversation_id, role, content, status) "
            "VALUES (%s::uuid, 'assistant', 'stub', 'completed') RETURNING id::text",
            (conversation_id,),
        )
        message_id = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO message_citations "
            "(message_id, chunk_id, document_version_id, "
            " start_offset, end_offset, quote_hash) "
            "VALUES (%s::uuid, %s::uuid, %s::uuid, 0, 41, %s)",
            (message_id, ids["chunk_a"], ids["ver_a"], quote_hash),
        )
    return conversation_id


def test_open_citation_endpoint_returns_content(client, tokens, ids):
    response = client.get(
        f"/citations/{ids['chunk_a']}",
        headers={"Authorization": tokens["user_a"]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["chunk_id"] == ids["chunk_a"]
    assert body["document_version_id"] == ids["ver_a"]
    assert "住宿报销上限" in body["content"]
    assert "workspace_id" not in body


def test_open_citation_endpoint_rejects_stale_version(client, tokens, ids):
    """活动版本指针变了 → 旧 citation 404（不是 200）。"""
    try:
        _exec(
            "UPDATE documents SET current_version_id = NULL WHERE id = %s::uuid",
            (ids["doc_a"],),
        )
        response = client.get(
            f"/citations/{ids['chunk_a']}",
            headers={"Authorization": tokens["user_a"]},
        )
        assert response.status_code == 404
        assert "住宿报销上限" not in response.text
    finally:
        _exec(
            "UPDATE documents SET current_version_id = %s::uuid WHERE id = %s::uuid",
            (ids["ver_a"], ids["doc_a"]),
        )


def test_open_citation_endpoint_rejects_deleted_document(client, tokens, ids):
    try:
        _exec(
            "UPDATE documents SET deleted_at = now() WHERE id = %s::uuid",
            (ids["doc_a"],),
        )
        response = client.get(
            f"/citations/{ids['chunk_a']}",
            headers={"Authorization": tokens["user_a"]},
        )
        assert response.status_code == 404
        assert "住宿报销上限" not in response.text
    finally:
        _exec(
            "UPDATE documents SET deleted_at = NULL WHERE id = %s::uuid",
            (ids["doc_a"],),
        )


def test_open_citation_endpoint_rejects_revoked_member(client, tokens, ids):
    """撤权后旧链接必须 404（require 走的是独立连接，所以要提交删除）。"""
    try:
        _exec(
            "DELETE FROM memberships WHERE user_id = %s::uuid AND workspace_id = %s::uuid",
            (ids["user_a"], ids["wa"]),
        )
        response = client.get(
            f"/citations/{ids['chunk_a']}",
            headers={"Authorization": tokens["user_a"]},
        )
        assert response.status_code == 404
        assert "住宿报销上限" not in response.text
    finally:
        _exec(
            "INSERT INTO memberships (user_id, workspace_id, role) "
            "VALUES (%s::uuid, %s::uuid, 'contributor') "
            "ON CONFLICT (user_id, workspace_id) DO NOTHING",
            (ids["user_a"], ids["wa"]),
        )


def test_open_citation_endpoint_rejects_tampered_chunk(client, tokens, ids):
    """落库引用的 quote_hash 与当前正文不符 → 404，且不泄露被替换后的正文。"""
    original = _chunk_text(ids)
    quote_hash = hashlib.sha256(original.encode("utf-8")).hexdigest()
    conversation_id = _seed_citation(ids, quote_hash)
    try:
        _exec(
            "UPDATE indexed_chunks SET content = content || '（被替换）' "
            "WHERE id = %s::uuid",
            (ids["chunk_a"],),
        )
        response = client.get(
            f"/citations/{ids['chunk_a']}",
            headers={"Authorization": tokens["user_a"]},
        )
        assert response.status_code == 404
        assert "被替换" not in response.text
        assert original[:10] not in response.text
    finally:
        _exec(
            "UPDATE indexed_chunks SET content = %s WHERE id = %s::uuid",
            (original, ids["chunk_a"]),
        )
        _exec("DELETE FROM conversations WHERE id = %s::uuid", (conversation_id,))


def test_open_citation_endpoint_allows_uncited_chunk(client, tokens, ids):
    """从未被引用过的片段：没有哈希可比，按"当前版本 + 权限"放行（06 §5.4）。"""
    response = client.get(
        f"/citations/{ids['chunk_b']}",
        headers={"Authorization": tokens["user_b"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["chunk_id"] == ids["chunk_b"]
