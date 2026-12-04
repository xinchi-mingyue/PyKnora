"""M1-1 接口契约：request_id、统一错误体、健康检查（契约 A2/A4/A5）。

覆盖 API-01～04 中的契约部分：
- `/health` 存活探针行为不变；
- `/healthz` 正常返回 200，数据库不可达返回 503；
- 合法 / 非法 X-Request-ID 的处理；
- 401/403/404/409/422/500/503 七类错误体都带 request_id，且与响应头一致。
"""

import uuid

import psycopg
from fastapi.testclient import TestClient

from app.main import app
from tests.conftest import _dsn

_FAKE_500_PATH = "/__test_only_500"


def _boom() -> None:
    raise RuntimeError("boom")


# 只注册一次；不进入 OpenAPI，不影响其他测试。
if not any(getattr(route, "path", "") == _FAKE_500_PATH for route in app.routes):
    app.add_api_route(_FAKE_500_PATH, _boom, include_in_schema=False)


def _auth(tokens: dict[str, str], key: str = "user_a") -> dict[str, str]:
    return {"Authorization": tokens[key]}


def _assert_error_contract(response, status_code: int) -> dict:
    assert response.status_code == status_code, response.text
    body = response.json()
    assert body["request_id"]
    assert response.headers["X-Request-ID"] == body["request_id"]
    return body


def test_health_liveness_unchanged(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_healthz_ready(client):
    response = client.get("/healthz")
    assert response.status_code == 200, response.text
    assert response.json() == {"status": "ok", "database": "ok"}


def test_healthz_database_unavailable(client, monkeypatch):
    def _fail(*args, **kwargs):
        raise psycopg.OperationalError("database down")

    monkeypatch.setattr("app.main.psycopg.connect", _fail)

    response = client.get("/healthz")
    body = _assert_error_contract(response, 503)
    assert body["code"] == "dependency_unavailable"
    assert "postgresql://" not in response.text


def test_valid_request_id_is_forwarded(client):
    request_id = "req_12345678"
    response = client.get("/health", headers={"X-Request-ID": request_id})
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == request_id


def test_invalid_request_id_is_replaced(client):
    response = client.get("/health", headers={"X-Request-ID": "bad id!"})
    assert response.status_code == 200
    generated = response.headers["X-Request-ID"]
    assert generated != "bad id!"
    uuid.UUID(generated)  # 必须是合法 UUID4


def test_401_has_request_id(client, ids):
    response = client.get(f"/workspaces/{ids['wa']}/knowledge-bases")
    body = _assert_error_contract(response, 401)
    assert body["code"] == "unauthenticated"


def test_403_has_request_id(client, tokens, ids):
    response = client.post(
        f"/workspaces/{ids['wb']}/knowledge-bases",
        headers=_auth(tokens),
        json={"name": "越权库"},
    )
    body = _assert_error_contract(response, 403)
    assert body["code"] == "forbidden"


def test_404_has_request_id(client, tokens):
    response = client.get(f"/citations/{uuid.uuid4()}", headers=_auth(tokens))
    body = _assert_error_contract(response, 404)
    assert body["code"] == "not_found"


def test_422_has_request_id(client, tokens, ids):
    response = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases",
        headers=_auth(tokens),
        json={},
    )
    body = _assert_error_contract(response, 422)
    assert body["code"] == "validation_error"


def test_409_has_request_id(client, tokens, ids):
    conversation = client.post(
        f"/workspaces/{ids['wa']}/conversations",
        headers=_auth(tokens),
        json={"kb_ids": [ids["kb_a"]]},
    )
    assert conversation.status_code == 201, conversation.text
    conversation_id = conversation.json()["id"]

    with psycopg.connect(_dsn(), autocommit=True) as conn:
        run_id = conn.execute(
            """
            INSERT INTO agent_runs (conversation_id, user_id, status)
            VALUES (%s, %s, 'running')
            RETURNING id::text
            """,
            (conversation_id, ids["user_a"]),
        ).fetchone()[0]

    try:
        first = client.post(f"/agent-runs/{run_id}/cancel", headers=_auth(tokens))
        assert first.status_code == 200, first.text
        second = client.post(f"/agent-runs/{run_id}/cancel", headers=_auth(tokens))
        body = _assert_error_contract(second, 409)
        assert body["code"] == "conflict"
    finally:
        with psycopg.connect(_dsn(), autocommit=True) as conn:
            conn.execute("DELETE FROM conversations WHERE id = %s", (conversation_id,))


def test_500_has_request_id():
    strict_client = TestClient(app, raise_server_exceptions=False)
    response = strict_client.get(_FAKE_500_PATH)
    body = _assert_error_contract(response, 500)
    assert body["code"] == "internal_error"
    assert "boom" not in response.text
    assert "Traceback" not in response.text
