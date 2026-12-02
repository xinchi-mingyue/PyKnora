"""契约附录 A：G2（追加版本）、G3（删除文档）与状态回写（契约 B1 #3）。

- 追加版本/删除文档的**越权**用例依赖成员一的真 `require()`；当前是放行桩，
  跨工作区会“成功”，所以这两条标 skip，等真鉴权接上再取消（见 07-未完成与风险清单）。
- 状态回写不是 HTTP 接口：直接调 service 模拟 2B 回传，验证状态机与 failure_reason。
"""

from uuid import uuid4

import pytest
from fastapi import HTTPException

from app.db import get_db
from app.services import document_versions as document_service


def _headers(tokens: dict[str, str]) -> dict[str, str]:
    return {"Authorization": tokens["admin_a"]}


def _url(ids: dict[str, str], suffix: str = "") -> str:
    return f"/workspaces/{ids['wa']}/knowledge-bases{suffix}"


def _create_kb(client, tokens, ids) -> dict:
    payload = {"name": f"版本链测试库-{uuid4().hex[:8]}", "description": "G2/G3"}
    response = client.post(_url(ids), json=payload, headers=_headers(tokens))
    assert response.status_code == 201, response.text
    return response.json()


def _import_to_kb(client, tokens, kb: dict, filename: str, content: str) -> dict:
    response = client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        json={"filename": filename, "content": content, "source_type": "upload"},
        headers=_headers(tokens),
    )
    assert response.status_code == 202, response.text
    return response.json()


def _add_version(client, tokens, document_id: str, filename: str, content: str):
    return client.post(
        f"/documents/{document_id}/versions",
        json={"filename": filename, "content": content, "source_type": "upload"},
        headers=_headers(tokens),
    )


# ------------------------------------------------------------------ 直接操作库


def _run_in_db(fn):
    """借 app.db.get_db 拿连接（与线上同一条连接串），成功后提交。"""
    generator = get_db()
    conn = next(generator)
    try:
        result = fn(conn)
        conn.commit()
        return result
    finally:
        conn.close()


def _mark_status(version_id: str, status: str, reason: str | None = None):
    return _run_in_db(
        lambda conn: document_service.mark_version_status(
            conn, version_id, status, reason
        )
    )


def _seed_chunk(version_id: str, kb_id: str, text: str = "差旅报销制度正文片段") -> str:
    """给某个版本补一条片段（测试数据，不是业务代码）。

    导入链路现在会真的调用 2B 索引、写 chunk_no=1；这里用 9001 避开真实片段的
    编号，否则会撞唯一约束 (generation_id, document_version_id, chunk_no)。
    """
    chunk_id = str(uuid4())

    def _do(conn):
        generation_id = conn.execute(
            "SELECT active_generation_id FROM knowledge_bases WHERE id = %s::uuid",
            (kb_id,),
        ).fetchone()[0]
        if generation_id is None:
            generation_id = conn.execute(
                """
                INSERT INTO index_generations (kb_id, generation_no, config_fingerprint, status)
                VALUES (%s::uuid, 1, 'cfg-test', 'active')
                RETURNING id
                """,
                (kb_id,),
            ).fetchone()[0]

        conn.execute(
            """
            INSERT INTO indexed_chunks
                (id, generation_id, document_version_id, chunk_no, content, source_position)
            VALUES (%s::uuid, %s::uuid, %s::uuid, 9001, %s, %s)
            """,
            (
                chunk_id,
                str(generation_id),
                version_id,
                text,
                '{"char_start": 0, "char_end": 10, "section": "1. 住宿标准"}',
            ),
        )
        return chunk_id

    return _run_in_db(_do)


def _count_chunks(version_id: str) -> int:
    return _run_in_db(
        lambda conn: conn.execute(
            "SELECT count(*) FROM indexed_chunks WHERE document_version_id = %s::uuid",
            (version_id,),
        ).fetchone()[0]
    )


# ------------------------------------------------------------------ G2 追加版本


def test_add_version_creates_v2(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    v1 = _import_to_kb(
        client, tokens, kb, "travel_policy_v1.md", "差旅制度 v1：住宿上限 500 元。"
    )

    response = _add_version(
        client,
        tokens,
        v1["document_id"],
        "travel_policy_v2.md",
        "差旅制度 v2：住宿上限 600 元。",
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["result"] == "created"
    assert body["version_no"] == 2
    assert body["document_id"] == v1["document_id"]
    assert body["version_id"] != v1["version_id"]

    versions = client.get(
        f"/documents/{v1['document_id']}/versions", headers=_headers(tokens)
    ).json()
    assert [item["version_no"] for item in versions] == [2, 1]
    assert all(item["status"] == "ready" for item in versions)

    docs = client.get(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        headers=_headers(tokens),
    ).json()
    assert docs[0]["latest_version"] == 2  # current_version_id 已指向 v2


def test_duplicate_content_returns_unchanged(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    text = "差旅制度：住宿上限 500 元。"
    v1 = _import_to_kb(client, tokens, kb, "travel_policy_v1.md", text)

    response = _add_version(
        client, tokens, v1["document_id"], "travel_policy_copy.md", text
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["result"] == "unchanged"
    assert body["version_id"] == v1["version_id"]
    assert body["version_no"] == 1

    versions = client.get(
        f"/documents/{v1['document_id']}/versions", headers=_headers(tokens)
    ).json()
    assert len(versions) == 1


def test_duplicate_after_normalization_is_unchanged(client, tokens, ids):
    """契约议题二：CRLF / 首尾空白 / 全角数字规范化后相同，就算同一内容。"""
    kb = _create_kb(client, tokens, ids)
    v1 = _import_to_kb(
        client, tokens, kb, "policy.md", "住宿上限５００元\r\n餐补 100 元。"
    )

    response = _add_version(
        client,
        tokens,
        v1["document_id"],
        "policy_copy.md",
        "\n住宿上限500元\n餐补 100 元。\n",
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "unchanged"


def test_add_version_rejects_bad_type(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    v1 = _import_to_kb(client, tokens, kb, "policy.md", "正文")
    response = _add_version(client, tokens, v1["document_id"], "policy.pdf", "正文")
    assert response.status_code == 415
    assert response.json()["code"] == "unsupported_media_type"


def test_add_version_to_missing_document_is_404(client, tokens, ids):
    response = _add_version(client, tokens, str(uuid4()), "policy.md", "正文")
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


# ------------------------------------------------------------------ G3 删除文档


def test_delete_document_cascades_chunks_and_citation(client, tokens, ids):
    """AUTH-10 的直接版本：删文档后旧 Chunk ID 取不到正文，B4 第②步确实执行。"""
    kb = _create_kb(client, tokens, ids)
    imported = _import_to_kb(
        client, tokens, kb, "policy.md", "差旅制度：住宿上限 500 元。"
    )
    chunk_id = _seed_chunk(imported["version_id"], kb["id"])

    # 删之前能读到
    assert (
        client.get(f"/citations/{chunk_id}", headers=_headers(tokens)).status_code
        == 200
    )

    response = client.delete(
        f"/documents/{imported['document_id']}", headers=_headers(tokens)
    )
    assert response.status_code == 204, response.text

    assert _count_chunks(imported["version_id"]) == 0
    assert (
        client.get(f"/citations/{chunk_id}", headers=_headers(tokens)).status_code
        == 404
    )
    assert (
        client.get(
            f"/documents/{imported['document_id']}/versions", headers=_headers(tokens)
        ).status_code
        == 404
    )


def test_deleted_document_is_not_in_list(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_to_kb(client, tokens, kb, "policy.md", "待删文档")
    client.delete(f"/documents/{imported['document_id']}", headers=_headers(tokens))

    docs = client.get(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        headers=_headers(tokens),
    ).json()
    assert all(item["document_id"] != imported["document_id"] for item in docs)


# ------------------------------------------------------------------ 状态回写


def test_status_callback_ready(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_to_kb(
        client, tokens, kb, "policy.md", "差旅制度：住宿上限 500 元。"
    )

    # 导入时切片已同步完成，版本初始就是 ready；先回到 processing 再验证回写链路
    _mark_status(imported["version_id"], "processing")
    updated = _mark_status(imported["version_id"], "ready")
    assert updated.parse_status == "ready"
    assert updated.failure_reason is None

    docs = client.get(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        headers=_headers(tokens),
    ).json()
    assert docs[0]["latest_status"] == "ready"


def test_status_callback_failed_records_reason(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_to_kb(
        client, tokens, kb, "policy.md", "差旅制度：住宿上限 500 元。"
    )

    _mark_status(imported["version_id"], "processing")
    _mark_status(imported["version_id"], "failed", "PDF 解析失败：文档已加密")

    docs = client.get(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        headers=_headers(tokens),
    ).json()
    assert docs[0]["latest_status"] == "failed"
    assert docs[0]["latest_failure_reason"] == "PDF 解析失败：文档已加密"

    versions = client.get(
        f"/documents/{imported['document_id']}/versions", headers=_headers(tokens)
    ).json()
    assert versions[0]["failure_reason"] == "PDF 解析失败：文档已加密"


def test_retry_after_failure_clears_reason(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_to_kb(
        client, tokens, kb, "policy.md", "差旅制度：住宿上限 500 元。"
    )

    # 导入后是 ready，模拟 2B 重新处理：ready → processing → failed
    _mark_status(imported["version_id"], "processing")
    _mark_status(imported["version_id"], "failed", "切分超时")
    _mark_status(imported["version_id"], "processing")
    updated = _mark_status(imported["version_id"], "ready")

    assert updated.parse_status == "ready"
    assert updated.failure_reason is None  # 重试成功后不留旧错误


def test_failed_requires_reason(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_to_kb(client, tokens, kb, "policy.md", "正文")

    # 导入后是 ready；先进入 processing，才能验证“failed 必须带原因”
    _mark_status(imported["version_id"], "processing")
    with pytest.raises(HTTPException) as excinfo:
        _mark_status(imported["version_id"], "failed")
    assert excinfo.value.status_code == 400
    assert "failure_reason" in excinfo.value.detail["message"]


def test_illegal_transition_is_rejected(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_to_kb(client, tokens, kb, "policy.md", "正文")
    _mark_status(imported["version_id"], "processing")
    _mark_status(imported["version_id"], "ready")

    with pytest.raises(HTTPException) as excinfo:
        _mark_status(imported["version_id"], "failed", "不该允许 ready → failed")
    assert excinfo.value.status_code == 400
    assert "非法状态转移" in excinfo.value.detail["message"]


def test_unknown_status_is_rejected(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = _import_to_kb(client, tokens, kb, "policy.md", "正文")

    with pytest.raises(HTTPException) as excinfo:
        _mark_status(imported["version_id"], "done")
    assert excinfo.value.status_code == 400


# ------------------------------------------------------------------ 交接①给 2B 的读取入口


def test_read_original_for_2b(client, tokens, ids):
    """2B 拿 version_id 就能取到原文与来源信息，不用自己拼 storage 路径。"""
    kb = _create_kb(client, tokens, ids)
    text = "差旅制度：住宿上限 500 元。\n餐补 100 元。"
    imported = _import_to_kb(client, tokens, kb, "policy.md", text)

    payload = _run_in_db(
        lambda conn: document_service.read_original(conn, imported["version_id"])
    )
    assert payload["content"] == text
    assert payload["filename"] == "policy.md"
    assert payload["mime_type"] == "text/markdown"
    assert payload["document_id"] == imported["document_id"]
    assert payload["workspace_id"] == kb["workspace_id"]
    assert payload["content_sha256"] == document_service.content_sha256(text)


def test_read_original_of_unknown_version_is_404(client, tokens, ids):
    with pytest.raises(HTTPException) as excinfo:
        _run_in_db(lambda conn: document_service.read_original(conn, str(uuid4())))
    assert excinfo.value.status_code == 404


# ------------------------------------------------------------------ 待真鉴权


@pytest.mark.skip(reason="require() 仍是放行桩：非成员追加版本会成功，等成员一接真鉴权")
def test_non_member_cannot_add_version(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    v1 = _import_to_kb(client, tokens, kb, "policy.md", "正文")

    response = client.post(
        f"/documents/{v1['document_id']}/versions",
        json={"filename": "policy_v2.md", "content": "新正文", "source_type": "upload"},
        headers={"Authorization": tokens["user_b"]},  # B 区 reader，对 A 区是非成员
    )
    assert response.status_code in (403, 404)
    assert ids["secret_marker"] not in response.text


@pytest.mark.skip(
    reason="require() 仍是放行桩：跨工作区访问文档目前会成功，等成员一接真鉴权"
)
def test_cross_workspace_document_is_404(client, tokens, ids):
    response = client.delete(f"/documents/{ids['doc_b']}", headers=_headers(tokens))
    assert response.status_code == 404
    assert ids["secret_marker"] not in response.text
