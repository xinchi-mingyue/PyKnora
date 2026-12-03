"""契约 D1 #14 / 缺口 G4：失败版本重试接口。

覆盖：
- failed → processing → ready，复用原 version_id 并重新切片；
- 非 failed（ready）→ 409，未知/已删除文档 → 404；
- 跨工作区、reader 写权限 → 403，响应不泄露他区内容；
- 重试成功后再次重试 → 409；
- 原文缺失时返回 200 + status=failed，原因落在版本上（不抛 500）。
"""

from uuid import uuid4

import psycopg

from app.auth.identity import issue_token
from tests.conftest import ID, SECRET_MARKER, _dsn


def _headers(tokens: dict[str, str], key: str = "user_a") -> dict[str, str]:
    return {"Authorization": tokens[key]}


def _create_kb(client, tokens, ids) -> dict:
    response = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases",
        json={"name": f"重试测试库-{uuid4().hex[:8]}", "description": "G4"},
        headers=_headers(tokens),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _import_document(client, tokens, kb: dict, content: str | None = None) -> dict:
    response = client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        json={
            "filename": f"重试制度-{uuid4().hex[:8]}.md",
            "content": content or f"报销制度正文-{uuid4().hex}，每月 15 日发薪。",
            "source_type": "upload",
        },
        headers=_headers(tokens),
    )
    assert response.status_code == 202, response.text
    return response.json()


def _retry(client, tokens, document_id: str, key: str = "user_a"):
    return client.post(
        f"/documents/{document_id}/retry",
        headers=_headers(tokens, key),
    )


# ------------------------------------------------------------------ 直接操作库


def _db(sql: str, params: tuple = ()) -> list[tuple]:
    with psycopg.connect(_dsn(), autocommit=True) as conn:
        cursor = conn.execute(sql, params)
        return cursor.fetchall() if cursor.description else []


def _mark_failed(version_id: str, reason: str = "上次切片失败") -> None:
    _db(
        "UPDATE document_versions SET parse_status='failed', failure_reason=%s "
        "WHERE id=%s",
        (reason, version_id),
    )


def _delete_chunks(version_id: str) -> None:
    _db("DELETE FROM indexed_chunks WHERE document_version_id=%s", (version_id,))


def _count_chunks(version_id: str) -> int:
    rows = _db(
        "SELECT count(*) FROM indexed_chunks WHERE document_version_id=%s",
        (version_id,),
    )
    return rows[0][0]


def _point_source_to_missing_file(version_id: str) -> None:
    _db(
        "UPDATE sources SET source_locator='missing/none.md' WHERE id="
        "(SELECT source_id FROM document_versions WHERE id=%s)",
        (version_id,),
    )


def _reader_token_a() -> str:
    """在工作区 A 造一个 reader，返回完整 Authorization 头。"""
    user_id = str(uuid4())
    with psycopg.connect(_dsn(), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO users (id, external_subject) VALUES (%s, %s) "
            "ON CONFLICT (id) DO NOTHING",
            (user_id, f"reader-{user_id}"),
        )
        conn.execute(
            "INSERT INTO memberships (user_id, workspace_id, role) VALUES "
            "(%s, %s, 'reader') ON CONFLICT DO NOTHING",
            (user_id, ID["wa"]),
        )
    return f"Bearer {issue_token(user_id)}"


# ------------------------------------------------------------------ 用例


def test_retry_failed_version_returns_ready_and_reindexes(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_document(client, tokens, kb)
    version_id = imported["version_id"]

    _mark_failed(version_id)
    _delete_chunks(version_id)
    assert _count_chunks(version_id) == 0

    response = _retry(client, tokens, imported["document_id"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body == {
        "document_id": imported["document_id"],
        "version_id": version_id,
        "status": "ready",
    }
    assert _count_chunks(version_id) > 0
    status_row = _db(
        "SELECT parse_status, failure_reason FROM document_versions WHERE id=%s",
        (version_id,),
    )[0]
    assert status_row == ("ready", None)


def test_retry_ready_version_returns_409(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_document(client, tokens, kb)

    response = _retry(client, tokens, imported["document_id"])

    assert response.status_code == 409, response.text
    assert response.json()["code"] == "conflict"


def test_retry_unknown_document_returns_404(client, tokens):
    response = _retry(client, tokens, str(uuid4()))

    assert response.status_code == 404, response.text
    assert response.json()["code"] == "not_found"


def test_retry_deleted_document_returns_404(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_document(client, tokens, kb)
    deleted = client.delete(
        f"/documents/{imported['document_id']}", headers=_headers(tokens)
    )
    assert deleted.status_code == 204, deleted.text

    response = _retry(client, tokens, imported["document_id"])

    assert response.status_code == 404, response.text


def test_retry_cross_workspace_forbidden_without_leak(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_document(client, tokens, kb)
    _mark_failed(imported["version_id"])

    response = _retry(client, tokens, imported["document_id"], key="user_b")

    assert response.status_code == 403, response.text
    assert SECRET_MARKER not in response.text


def test_retry_requires_write_role(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_document(client, tokens, kb)
    reader = _reader_token_a()

    response = client.post(
        f"/documents/{imported['document_id']}/retry",
        headers={"Authorization": reader},
    )

    assert response.status_code == 403, response.text
    assert response.json()["code"] == "forbidden"


def test_retry_twice_second_returns_409(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_document(client, tokens, kb)
    _mark_failed(imported["version_id"])

    first = _retry(client, tokens, imported["document_id"])
    second = _retry(client, tokens, imported["document_id"])

    assert first.status_code == 200, first.text
    assert second.status_code == 409, second.text


def test_retry_reports_failed_when_original_missing(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_document(client, tokens, kb)
    _mark_failed(imported["version_id"])
    _point_source_to_missing_file(imported["version_id"])

    response = _retry(client, tokens, imported["document_id"])

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "failed"
    assert "原文文件缺失" in body["failure_reason"]

    status_row = _db(
        "SELECT parse_status, failure_reason FROM document_versions WHERE id=%s",
        (imported["version_id"],),
    )[0]
    assert status_row[0] == "failed"
    assert "原文文件缺失" in status_row[1]
