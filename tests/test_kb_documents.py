"""2A 接口测试：知识库 CRUD、文档导入、版本历史、B4 删除、引用读取。

约定：
- 请求都要带 `Authorization: Bearer <user_id>`（假鉴权桩从头发里取 user_id）。
- 每个用例自建知识库、结束时删掉，避免依赖库里已有数据。
- 权限矩阵、跨工作区检索等 AUTH 用例由成员一/四补，这里只覆盖 2A 自己的归属检查。
"""

from uuid import uuid4


def _headers(tokens: dict[str, str]) -> dict[str, str]:
    return {"Authorization": tokens["admin_a"]}


def _url(ids: dict[str, str], suffix: str = "") -> str:
    return f"/workspaces/{ids['wa']}/knowledge-bases{suffix}"


def _create_kb(client, tokens, ids, name: str | None = None) -> dict:
    payload = {"name": name or f"测试库-{uuid4().hex[:8]}", "description": "2A 测试"}
    response = client.post(_url(ids), json=payload, headers=_headers(tokens))
    assert response.status_code == 201, response.text
    return response.json()


def test_create_list_update_delete(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    assert kb["workspace_id"] == ids["wa"]
    assert kb["deleted_at"] is None

    listed = client.get(_url(ids), headers=_headers(tokens)).json()
    assert any(item["id"] == kb["id"] for item in listed)

    new_name = kb["name"] + "-改"
    patched = client.patch(
        _url(ids, f"/{kb['id']}"), json={"name": new_name}, headers=_headers(tokens)
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == new_name
    assert patched.json()["description"] == "2A 测试"  # 没传的字段保持原值

    deleted = client.delete(_url(ids, f"/{kb['id']}"), headers=_headers(tokens))
    assert deleted.status_code == 204

    listed_after = client.get(_url(ids), headers=_headers(tokens)).json()
    assert all(item["id"] != kb["id"] for item in listed_after), (
        "删除后列表不得再返回该库"
    )


def test_create_kb_name_validation(client, tokens, ids):
    empty = client.post(_url(ids), json={"name": "  "}, headers=_headers(tokens))
    # 空白名由 service 判 400；长度问题由 pydantic 判 422，两者都必须走 D2 错误体
    assert empty.status_code == 400
    assert empty.json()["code"] == "invalid_input"

    too_long = "名" * 101
    response = client.post(_url(ids), json={"name": too_long}, headers=_headers(tokens))
    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"


def test_kb_of_other_workspace_is_404(client, tokens, ids):
    response = client.patch(
        _url(ids, f"/{ids['kb_b']}"), json={"name": "越权"}, headers=_headers(tokens)
    )
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_import_document_and_list(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    content = "# 差旅报销制度\n\n一线城市住宿标准为每天 500 元。\n"

    response = client.post(
        _url(ids, f"/{kb['id']}/documents"),
        json={"filename": "policy.md", "content": content, "source_type": "upload"},
        headers=_headers(tokens),
    )
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["version_no"] == 1
    assert body["status"] == "pending"
    assert body["document_id"] and body["version_id"]

    documents = client.get(
        _url(ids, f"/{kb['id']}/documents"), headers=_headers(tokens)
    ).json()
    assert [doc["document_id"] for doc in documents] == [body["document_id"]]
    assert documents[0]["latest_version"] == 1
    assert documents[0]["latest_status"] == "pending"

    versions = client.get(
        f"/documents/{body['document_id']}/versions", headers=_headers(tokens)
    ).json()
    assert len(versions) == 1
    assert versions[0]["version_no"] == 1
    assert len(versions[0]["sha256_prefix"]) == 12

    # 收尾：删库会把文档按 B4 一起清掉
    assert (
        client.delete(_url(ids, f"/{kb['id']}"), headers=_headers(tokens)).status_code
        == 204
    )


def test_import_rejects_bad_type_and_size(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)

    bad_type = client.post(
        _url(ids, f"/{kb['id']}/documents"),
        json={"filename": "policy.pdf", "content": "x"},
        headers=_headers(tokens),
    )
    assert bad_type.status_code == 415
    assert bad_type.json()["code"] == "unsupported_media_type"

    too_big = client.post(
        _url(ids, f"/{kb['id']}/documents"),
        json={"filename": "policy.md", "content": "x" * (1024 * 1024 + 1)},
        headers=_headers(tokens),
    )
    assert too_big.status_code == 413
    assert too_big.json()["code"] == "payload_too_large"

    empty = client.post(
        _url(ids, f"/{kb['id']}/documents"),
        json={"filename": "policy.md", "content": "   "},
        headers=_headers(tokens),
    )
    assert empty.status_code == 400

    client.delete(_url(ids, f"/{kb['id']}"), headers=_headers(tokens))


def test_import_into_other_workspace_kb_is_404(client, tokens, ids):
    response = client.post(
        _url(ids, f"/{ids['kb_b']}/documents"),
        json={"filename": "policy.md", "content": "正文"},
        headers=_headers(tokens),
    )
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_delete_kb_cascades_documents(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    imported = client.post(
        _url(ids, f"/{kb['id']}/documents"),
        json={"filename": "policy.md", "content": "正文内容"},
        headers=_headers(tokens),
    ).json()

    assert (
        client.delete(_url(ids, f"/{kb['id']}"), headers=_headers(tokens)).status_code
        == 204
    )

    # 文档已按 B4 逻辑删除：版本历史必须 404，不能还能取到
    versions = client.get(
        f"/documents/{imported['document_id']}/versions", headers=_headers(tokens)
    )
    assert versions.status_code == 404
    assert versions.json()["code"] == "not_found"


def test_citation_returns_content(client, tokens, ids):
    # chunk_b 属于工作区 B，必须用 B 的成员打开。用 A 的 admin 会先被越权拦成 404，
    # 那样测到的是权限而不是"能否取到正文"——真鉴权合入后才会暴露这一点。
    response = client.get(
        f"/citations/{ids['citation_b']}",
        headers={"Authorization": tokens["user_b"]},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["chunk_id"] == ids["citation_b"]
    assert "保密制度正文" in body["content"]
    assert isinstance(body["source_position"], dict)
    assert "workspace_id" not in body


def test_deleted_document_citation_is_404(client, tokens, ids):
    # deleted_citation 同样属于 B 工作区：用 B 的成员访问，404 才是"文档已删"造成的，
    # 而不是"A 区用户无权访问 B 区"造成的（否则这条用例在真鉴权下会假通过）。
    response = client.get(
        f"/citations/{ids['deleted_citation']}",
        headers={"Authorization": tokens["user_b"]},
    )
    assert response.status_code == 404
    # 拒绝时不得带出 B 工作区的任何正文标记
    assert ids["secret_marker"] not in response.text


def test_unknown_citation_is_404(client, tokens, ids):
    response = client.get(f"/citations/{uuid4()}", headers=_headers(tokens))
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


def test_document_versions_of_existing_doc(client, tokens, ids):
    response = client.get(
        f"/documents/{ids['doc_a']}/versions", headers=_headers(tokens)
    )
    assert response.status_code == 200, response.text
    versions = response.json()
    assert versions and versions[0]["status"] == "ready"
