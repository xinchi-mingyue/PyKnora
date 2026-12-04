"""M1-5 引用打开二次授权：活动版本切换后，旧引用链接必须 404。"""

import hashlib
from uuid import uuid4

import psycopg
import pytest

from tests.conftest import A_TEXT, ID, _dsn


def _db_ready() -> bool:
    try:
        with psycopg.connect(_dsn(), connect_timeout=2):
            return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _db_ready(), reason="需要 PostgreSQL（docker compose up -d + 003 迁移）"
)


def _auth(tokens):
    return {"Authorization": tokens["user_a"]}


@pytest.fixture
def conn():
    connection = psycopg.connect(_dsn(), autocommit=True)
    try:
        yield connection
    finally:
        connection.close()


def test_current_citation_is_readable(client, tokens, ids):
    response = client.get(f"/citations/{ids['chunk_a']}", headers=_auth(tokens))
    assert response.status_code == 200, response.text
    assert A_TEXT in response.json()["content"]


def test_citation_quote_hash_matches_chunk(client, tokens, ids, monkeypatch):
    """回答引用必须带 chunk 原文的 SHA-256，供后续读取时复核（生成侧）。"""
    monkeypatch.setenv("CHAT_PROVIDER", "stub")
    monkeypatch.delenv("STUB_CITATION", raising=False)
    created = client.post(
        f"/workspaces/{ids['wa']}/conversations",
        headers=_auth(tokens),
        json={"kb_ids": [ids["kb_a"]]},
    )
    assert created.status_code == 201, created.text

    response = client.post(
        f"/conversations/{created.json()['id']}/messages",
        headers=_auth(tokens),
        json={"content": "住宿报销上限"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "completed"
    citations = body["message"]["citations"]
    assert len(citations) == 1
    assert citations[0]["chunk_id"] == ids["chunk_a"]
    assert (
        citations[0]["quote_hash"] == hashlib.sha256(A_TEXT.encode("utf-8")).hexdigest()
    )


def test_revoked_membership_citation_is_404(client, tokens, ids, conn):
    """撤权后打开旧引用 → 404，且不返回正文。"""
    try:
        conn.execute(
            "DELETE FROM memberships "
            "WHERE user_id = %s::uuid AND workspace_id = %s::uuid",
            (ids["user_a"], ids["wa"]),
        )
        response = client.get(f"/citations/{ids['chunk_a']}", headers=_auth(tokens))
        assert response.status_code == 404, response.text
        assert A_TEXT not in response.text
    finally:
        conn.execute(
            "INSERT INTO memberships (user_id, workspace_id, role) "
            "VALUES (%s::uuid, %s::uuid, 'contributor') "
            "ON CONFLICT (user_id, workspace_id) DO UPDATE SET role = 'contributor'",
            (ids["user_a"], ids["wa"]),
        )


def test_deleted_document_citation_is_404(client, tokens, ids, conn):
    """文档删除后打开旧引用 → 404，且不返回正文。"""
    try:
        conn.execute(
            "UPDATE documents SET deleted_at = now() WHERE id = %s::uuid",
            (ids["doc_a"],),
        )
        response = client.get(f"/citations/{ids['chunk_a']}", headers=_auth(tokens))
        assert response.status_code == 404, response.text
        assert A_TEXT not in response.text
    finally:
        conn.execute(
            "UPDATE documents SET deleted_at = NULL WHERE id = %s::uuid",
            (ids["doc_a"],),
        )


def test_old_version_citation_is_404(client, tokens, ids, conn):
    """current_version_id 指向 v2 后，v1 的片段不能再通过旧链接打开。"""
    ver2 = str(uuid4())
    with conn.cursor() as cur:
        cur.execute(
            "DELETE FROM document_versions WHERE document_id = %s AND version_no = 2",
            (ID["doc_a"],),
        )
        cur.execute(
            """
            INSERT INTO document_versions
                   (id, document_id, source_id, content_sha256, version_no, parse_status)
            VALUES (%s, %s, %s, %s, 2, 'ready')
            """,
            (
                ver2,
                ID["doc_a"],
                ID["src_a"],
                hashlib.sha256(b"day03-v2").hexdigest(),
            ),
        )
        cur.execute(
            "UPDATE documents SET current_version_id = %s WHERE id = %s",
            (ver2, ID["doc_a"]),
        )
    try:
        response = client.get(f"/citations/{ids['chunk_a']}", headers=_auth(tokens))
        assert response.status_code == 404
        assert A_TEXT not in response.text
    finally:
        conn.execute(
            "UPDATE documents SET current_version_id = %s WHERE id = %s",
            (ID["ver_a"], ID["doc_a"]),
        )
        conn.execute("DELETE FROM document_versions WHERE id = %s", (ver2,))
