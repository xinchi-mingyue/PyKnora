"""M1-1 deny：跨工作区的检索 / 会话 / 引用一律 404，且不泄露 B 的标题或正文。"""

from uuid import uuid4

import psycopg
import pytest

from tests.conftest import SECRET_MARKER, _dsn


def _db_ready() -> bool:
    try:
        with psycopg.connect(_dsn(), connect_timeout=2):
            return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _db_ready(), reason="需要 PostgreSQL（docker compose up -d + 003 迁移）"
)


def _auth(tokens, name="user_a"):
    return {"Authorization": tokens[name]}


@pytest.fixture
def conn():
    connection = psycopg.connect(_dsn(), autocommit=True)
    try:
        yield connection
    finally:
        connection.close()


def test_cross_workspace_search_is_404(client, tokens, ids):
    response = client.post(
        f"/workspaces/{ids['wb']}/knowledge-bases/{ids['kb_b']}/search",
        headers=_auth(tokens, "user_a"),
        json={"query": "保密制度"},
    )
    assert response.status_code == 404
    assert SECRET_MARKER not in response.text


def test_search_does_not_trust_url_workspace(client, tokens, ids):
    """URL 写 A 的工作区、kb 用 B 的：仍按 kb 的真实归属判权。"""
    response = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{ids['kb_b']}/search",
        headers=_auth(tokens, "user_a"),
        json={"query": "保密制度"},
    )
    assert response.status_code == 404
    assert SECRET_MARKER not in response.text


def test_create_conversation_with_foreign_kb_is_404(client, tokens, ids):
    response = client.post(
        f"/workspaces/{ids['wa']}/conversations",
        headers=_auth(tokens, "user_a"),
        json={"kb_ids": [ids["kb_b"]]},
    )
    assert response.status_code == 404
    assert SECRET_MARKER not in response.text


def test_message_in_conversation_bound_to_foreign_kb_is_404(client, tokens, ids, conn):
    """历史会话里残留了 B 的 kb：提问时逐 KB 重新判权，仍然 404。"""
    conversation_id = str(uuid4())
    conn.execute(
        """
        INSERT INTO conversations (id, workspace_id, user_id, kb_ids)
        VALUES (%s, %s, %s, %s::uuid[])
        """,
        (conversation_id, ids["wa"], ids["user_a"], [ids["kb_b"]]),
    )
    try:
        response = client.post(
            f"/conversations/{conversation_id}/messages",
            headers=_auth(tokens, "user_a"),
            json={"content": "财务保密制度写了什么？"},
        )
        assert response.status_code == 404
        assert SECRET_MARKER not in response.text
    finally:
        conn.execute("DELETE FROM conversations WHERE id = %s", (conversation_id,))


def test_citation_of_foreign_chunk_is_404(client, tokens, ids):
    response = client.get(
        f"/citations/{ids['chunk_b']}",
        headers=_auth(tokens, "user_a"),
    )
    assert response.status_code == 404
    assert SECRET_MARKER not in response.text


def test_missing_token_is_401(client, ids):
    """检索、建会话、读引用三处都必须先认证，不能借 404 绕过。"""
    responses = [
        client.post(
            f"/workspaces/{ids['wa']}/knowledge-bases/{ids['kb_a']}/search",
            json={"query": "考勤"},
        ),
        client.post(
            f"/workspaces/{ids['wa']}/conversations",
            json={"kb_ids": [ids["kb_a"]]},
        ),
        client.get(f"/citations/{ids['chunk_a']}"),
    ]
    for response in responses:
        assert response.status_code == 401, response.text
        assert SECRET_MARKER not in response.text


def test_workspace_b_owner_can_read_own_citation(client, tokens, ids):
    """对照：B 的成员读同一个引用应 200，证明拒绝来自授权而非数据不存在。"""
    response = client.get(
        f"/citations/{ids['chunk_b']}",
        headers=_auth(tokens, "user_b"),
    )
    assert response.status_code == 200, response.text
    assert SECRET_MARKER in response.json()["content"]
