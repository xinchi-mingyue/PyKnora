"""`process_version()`（契约 B1 交接①）的回归用例。

守的是交付①真正接通后最容易退回去的三件事：

1. 导入成功后 `parse_status` 必须是 `ready`，且片段真的写进了库；
2. 索引失败时文档仍然存在、状态是 `failed`、带可读原因——并且 SAVEPOINT
   把新建的 `building` 代次一起撤销了，否则下一次导入会被 `start_generation`
   以"已有 building 代次"拒绝；
3. 不支持的格式由 2B 折成 `failed / unsupported_format` 回传，不抛异常。
"""

from uuid import uuid4

import psycopg

from app.db import get_db
from app.services import indexing
from app.services.chunking import ChunkingError
from tests.conftest import _dsn


def _headers(tokens: dict[str, str]) -> dict[str, str]:
    return {"Authorization": tokens["admin_a"]}


def _create_kb(client, tokens, ids) -> dict:
    response = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases",
        json={"name": f"pv-{uuid4().hex[:8]}"},
        headers=_headers(tokens),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _import(
    client,
    tokens,
    ids,
    kb,
    content: str = "# 制度\n\n住宿上限 500 元。",
    filename: str = "p.md",
):
    return client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{kb['id']}/documents",
        json={"filename": filename, "content": content, "source_type": "upload"},
        headers=_headers(tokens),
    )


def _query(sql: str, params=()):
    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetchall()


def test_import_marks_ready_and_writes_chunks(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)

    response = _import(client, tokens, ids, kb)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "ready"

    chunks = _query(
        "SELECT count(*) FROM indexed_chunks WHERE document_version_id = %s::uuid",
        (body["version_id"],),
    )
    assert chunks[0][0] > 0, "状态 ready 但片段为零，就是契约里最忌的脏数据"

    generations = _query(
        "SELECT status FROM index_generations WHERE kb_id = %s::uuid",
        (kb["id"],),
    )
    assert generations and generations[0][0] == "active", "首次导入应自动建代次并激活"


def test_index_failure_keeps_document_and_marks_failed(
    client, tokens, ids, monkeypatch
):
    kb = _create_kb(client, tokens, ids)

    def boom(*args, **kwargs):
        raise ChunkingError("人为制造的切分失败")

    monkeypatch.setattr(indexing, "index_version", boom)

    response = _import(client, tokens, ids, kb)
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "failed"

    rows = _query(
        """
        SELECT v.parse_status, v.failure_reason, d.deleted_at
          FROM document_versions v
          JOIN documents d ON d.id = v.document_id
         WHERE v.id = %s::uuid
        """,
        (body["version_id"],),
    )
    assert rows, "文档版本必须保留：索引失败不等于导入失败"
    parse_status, reason, deleted_at = rows[0]
    assert parse_status == "failed"
    assert reason, "failed 必须带可读原因"
    assert deleted_at is None

    leaked = _query(
        """
        SELECT count(*) FROM index_generations
         WHERE kb_id = %s::uuid AND status = 'building'
        """,
        (kb["id"],),
    )
    assert leaked[0][0] == 0, "失败后残留 building 代次，下一次导入会被拒"

    chunks = _query(
        "SELECT count(*) FROM indexed_chunks WHERE document_version_id = %s::uuid",
        (body["version_id"],),
    )
    assert chunks[0][0] == 0, "失败路径不能留下半截片段"

    versions = client.get(
        f"/documents/{body['document_id']}/versions", headers=_headers(tokens)
    ).json()
    assert versions[0]["status"] == "failed"
    assert versions[0]["failure_reason"] == reason


def test_process_version_reports_unsupported_format(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    body = _import(client, tokens, ids, kb).json()

    generator = get_db()
    conn = next(generator)
    try:
        result = indexing.process_version(
            conn,
            version_id=body["version_id"],
            parsed_text="正文",
            filename="legacy.doc",
        )
        conn.commit()
    finally:
        conn.close()

    assert result["status"] == "failed"
    assert result["error"] == "unsupported_format"
    assert result["message"] == indexing.FAILURE_REASONS["unsupported_format"]
    assert result["generation_id"] is None
