"""M1-4 停止条件：取消运行、终态只写一次、非发起人不可取消。"""

from uuid import uuid4

import psycopg
import pytest

from tests.conftest import _dsn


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


def _conversation(client, tokens, ids) -> str:
    response = client.post(
        f"/workspaces/{ids['wa']}/conversations",
        headers=_auth(tokens),
        json={"kb_ids": [ids["kb_a"]]},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _running_run(conn, conversation_id: str, user_id: str) -> str:
    row = conn.execute(
        """
        INSERT INTO agent_runs (conversation_id, user_id, status)
        VALUES (%s, %s, 'running')
        RETURNING id::text
        """,
        (conversation_id, user_id),
    ).fetchone()
    return row[0]


def test_owner_cancels_running_run(client, tokens, ids, conn):
    conversation_id = _conversation(client, tokens, ids)
    run_id = _running_run(conn, conversation_id, ids["user_a"])

    try:
        first = client.post(f"/agent-runs/{run_id}/cancel", headers=_auth(tokens))
        assert first.status_code == 200, first.text
        assert first.json()["status"] == "cancelled"

        # 终态只写一次：再次取消返回 409，不覆盖已有终态
        second = client.post(f"/agent-runs/{run_id}/cancel", headers=_auth(tokens))
        assert second.status_code == 409

        current = client.get(f"/agent-runs/{run_id}", headers=_auth(tokens))
        assert current.status_code == 200, current.text
        body = current.json()
        assert body["status"] == "cancelled"
        assert body["error_code"] == "CANCELLED"
        assert body["finished_at"] is not None
    finally:
        conn.execute("DELETE FROM conversations WHERE id = %s", (conversation_id,))


def test_non_owner_cannot_cancel(client, tokens, ids, conn):
    conversation_id = _conversation(client, tokens, ids)
    run_id = _running_run(conn, conversation_id, ids["user_a"])

    try:
        response = client.post(
            f"/agent-runs/{run_id}/cancel", headers=_auth(tokens, "user_b")
        )
        assert response.status_code == 404

        current = client.get(f"/agent-runs/{run_id}", headers=_auth(tokens))
        assert current.json()["status"] == "running"
    finally:
        conn.execute("DELETE FROM conversations WHERE id = %s", (conversation_id,))


def test_message_over_4000_chars_is_422(client, tokens, ids, conn):
    """单条消息上限 4000 字，4001 字必须被参数校验拦下。"""
    conversation_id = _conversation(client, tokens, ids)
    try:
        response = client.post(
            f"/conversations/{conversation_id}/messages",
            headers=_auth(tokens),
            json={"content": "安" * 4001},
        )
        assert response.status_code == 422, response.text
    finally:
        conn.execute("DELETE FROM conversations WHERE id = %s", (conversation_id,))


def test_unknown_run_is_404(client, tokens, ids):
    response = client.post(f"/agent-runs/{uuid4()}/cancel", headers=_auth(tokens))
    assert response.status_code == 404
