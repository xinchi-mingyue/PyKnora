"""M1-2 / M1-3a 身份链路与越权回归（契约 A1～A4、SEC-01/SEC-02）。

本文件只覆盖成员一负责的安全口径：
- 令牌缺失、格式错误、签名篡改、过期 → 401；
- URL / 请求头伪造身份无效；
- 非成员读 404、非成员写 403；
- 成员但角色不足 → 403（reader 写）；
- 合法 reader 读 → 200（用于证明 SEC-02 不能写成“角色不足读 404”）；
- jobs 读跨区 404、reader retry 403（与 test_jobs_api 互为补充）。
"""

import uuid

import psycopg
import pytest

from app.auth.identity import issue_token
from tests.conftest import ID, _dsn


def _auth(tokens: dict[str, str], key: str = "user_a") -> dict[str, str]:
    return {"Authorization": tokens[key]}


def _assert_no_secret(response, ids) -> None:
    assert ids["secret_marker"] not in response.text


# ---------------------------------------------------------------- 令牌


def test_missing_token_is_401(client, ids):
    response = client.get(f"/workspaces/{ids['wa']}/knowledge-bases")
    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


def test_malformed_token_is_401(client, ids):
    response = client.get(
        f"/workspaces/{ids['wa']}/knowledge-bases",
        headers={"Authorization": "Bearer not-a-token"},
    )
    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


def test_tampered_signature_is_401(client, tokens, ids):
    token = tokens["user_a"].removeprefix("Bearer ")
    tampered = token[:-4] + "0000"
    response = client.get(
        f"/workspaces/{ids['wa']}/knowledge-bases",
        headers={"Authorization": f"Bearer {tampered}"},
    )
    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


def test_expired_token_is_401(client, ids):
    expired = issue_token(ids["user_a"], ttl_seconds=-1)
    response = client.get(
        f"/workspaces/{ids['wa']}/knowledge-bases",
        headers={"Authorization": f"Bearer {expired}"},
    )
    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


# ---------------------------------------------------------------- 伪造身份


def test_spoofed_identity_headers_are_ignored(client, tokens, ids):
    """令牌是 A 的 user_a，附加 B 的 user_id/role 头不能改变身份。"""
    response = client.get(
        f"/workspaces/{ids['wb']}/knowledge-bases",
        headers={
            **_auth(tokens),
            "X-User-ID": ids["user_b"],
            "X-Role": "admin",
        },
    )
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"
    _assert_no_secret(response, ids)


def test_spoofed_workspace_path_is_checked_against_token(client, tokens, ids):
    """URL 写 A、令牌是 B 的 reader：必须按库中真实归属校验，不能信 URL。"""
    response = client.get(
        f"/workspaces/{ids['wa']}/knowledge-bases",
        headers=_auth(tokens, "user_b"),
    )
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"
    _assert_no_secret(response, ids)


# ---------------------------------------------------------------- 角色矩阵


def test_non_member_read_is_404(client, tokens, ids):
    response = client.get(
        f"/workspaces/{ids['wb']}/knowledge-bases", headers=_auth(tokens)
    )
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"
    _assert_no_secret(response, ids)


def test_non_member_write_is_403(client, tokens, ids):
    response = client.post(
        f"/workspaces/{ids['wb']}/knowledge-bases",
        headers=_auth(tokens),
        json={"name": "越权库"},
    )
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"
    _assert_no_secret(response, ids)


def test_reader_read_is_allowed(client, tokens, ids):
    """reader 有 kb:read：读 B 必须 200，不能按“角色不足读 404”实现。"""
    response = client.get(
        f"/workspaces/{ids['wb']}/knowledge-bases",
        headers=_auth(tokens, "user_b"),
    )
    assert response.status_code == 200, response.text
    _assert_no_secret(response, ids)


def test_reader_write_is_403(client, tokens, ids):
    """reader 没有 kb:write：成员但角色不足 → 403。"""
    response = client.post(
        f"/workspaces/{ids['wb']}/knowledge-bases",
        headers=_auth(tokens, "user_b"),
        json={"name": "reader 越权库"},
    )
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"


# ---------------------------------------------------------------- jobs 越权


def _new_document_version() -> str:
    version_id = str(uuid.uuid4())
    with psycopg.connect(_dsn(), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO document_versions
                   (id, document_id, source_id, content_sha256, version_no, parse_status)
            SELECT %s, %s, %s, %s,
                   coalesce(max(version_no), 0) + 1, 'pending'
              FROM document_versions WHERE document_id = %s::uuid
            """,
            (
                version_id,
                ID["doc_b"],
                ID["src_b"],
                uuid.uuid4().hex + uuid.uuid4().hex,
                ID["doc_b"],
            ),
        )
    return version_id


def _insert_failed_job(version_id: str) -> str:
    job_id = str(uuid.uuid4())
    with psycopg.connect(_dsn(), autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO ingestion_jobs
                   (id, workspace_id, document_id, document_version_id,
                    status, error_code, error_message)
            VALUES (%s, %s, %s, %s, 'failed', 'parse_error', 'PDF 解析失败')
            """,
            (job_id, ID["wb"], ID["doc_b"], version_id),
        )
    return job_id


@pytest.fixture
def failed_job():
    version_id = _new_document_version()
    job_id = _insert_failed_job(version_id)
    try:
        yield job_id
    finally:
        with psycopg.connect(_dsn(), autocommit=True) as conn:
            conn.execute("DELETE FROM ingestion_jobs WHERE id = %s", (job_id,))
            conn.execute("DELETE FROM document_versions WHERE id = %s", (version_id,))


def test_jobs_cross_workspace_read_is_404(client, tokens, failed_job, ids):
    response = client.get(f"/jobs/{failed_job}", headers=_auth(tokens))
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"
    _assert_no_secret(response, ids)


def test_jobs_reader_retry_is_403(client, tokens, failed_job):
    response = client.post(f"/jobs/{failed_job}/retry", headers=_auth(tokens, "user_b"))
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"
