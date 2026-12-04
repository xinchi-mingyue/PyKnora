"""Day04 补 Day02 遗留 G1 / G5，以及前端同源托管（契约 D1）。

覆盖：
- G1 `GET /workspaces/{wid}/knowledge-bases/{kid}`：正常 200、跨工作区 404、不存在 404、无令牌 401；
- G5 `GET /documents/{did}`：正常 200（状态是对外三态）、跨工作区 404、已删除 404、不存在 404；
- 前端托管：`GET /` 返回 index.html、`/static/*` 返回静态资源、未知路径仍是 JSON 404
  （不能被 catch-all 吞成 index.html）。
"""

import uuid


def _auth(tokens: dict[str, str], key: str = "user_a") -> dict[str, str]:
    return {"Authorization": tokens[key]}


# ---------------------------------------------------------------- G1 知识库详情


def test_get_knowledge_base_returns_detail(client, tokens, ids):
    r = client.get(
        f"/workspaces/{ids['wa']}/knowledge-bases/{ids['kb_a']}",
        headers=_auth(tokens),
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["id"] == ids["kb_a"]
    assert body["workspace_id"] == ids["wa"]
    assert body["name"]
    assert "created_at" in body


def test_get_knowledge_base_across_workspace_is_404(client, tokens, ids):
    """A 的 kb 用 B 的路径取：统一 404，不泄露标题。"""
    r = client.get(
        f"/workspaces/{ids['wb']}/knowledge-bases/{ids['kb_a']}",
        headers=_auth(tokens),
    )
    assert r.status_code == 404
    assert r.json()["code"] == "not_found"


def test_get_knowledge_base_unknown_is_404(client, tokens, ids):
    r = client.get(
        f"/workspaces/{ids['wa']}/knowledge-bases/{uuid.uuid4()}",
        headers=_auth(tokens),
    )
    assert r.status_code == 404


def test_get_knowledge_base_requires_token(client, ids):
    r = client.get(f"/workspaces/{ids['wa']}/knowledge-bases/{ids['kb_a']}")
    assert r.status_code == 401


# ---------------------------------------------------------------- G5 文档详情


def test_get_document_returns_detail(client, tokens, ids):
    r = client.get(f"/documents/{ids['doc_a']}", headers=_auth(tokens))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["document_id"] == ids["doc_a"]
    assert body["kb_id"] == ids["kb_a"]
    assert body["current_version_id"] == ids["ver_a"]
    # 对外只暴露三种状态，内部的 processing 折回 pending（契约 D3）
    assert body["latest_status"] in ("pending", "ready", "failed")
    assert body["latest_version"] >= 1


def test_get_document_across_workspace_is_404(client, tokens, ids):
    """user_b 取 A 区文档：读操作统一 404。"""
    r = client.get(f"/documents/{ids['doc_a']}", headers=_auth(tokens, "user_b"))
    assert r.status_code == 404
    assert r.json()["code"] == "not_found"
    assert ids["secret_marker"] not in r.text


def test_get_deleted_document_is_404(client, tokens, ids):
    """夹具里 doc_deleted 是已逻辑删除的文档。"""
    r = client.get(f"/documents/{ids['doc_deleted']}", headers=_auth(tokens, "user_b"))
    assert r.status_code == 404


def test_get_document_unknown_is_404(client, tokens):
    r = client.get(f"/documents/{uuid.uuid4()}", headers=_auth(tokens))
    assert r.status_code == 404


# ---------------------------------------------------------------- 前端同源托管


def test_frontend_index_is_served(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "PyKnora" in r.text


def test_frontend_static_assets_are_served(client):
    for path, kind in (("/static/styles.css", "css"), ("/static/app.js", "javascript")):
        r = client.get(path)
        assert r.status_code == 200, path
        assert kind in r.headers["content-type"], (path, r.headers["content-type"])


def test_unknown_path_is_still_json_404(client):
    """托管不能做成 catch-all：未知路径必须还是 JSON 404，否则 API 的 404 语义被吞掉。"""
    r = client.get("/no-such-path")
    assert r.status_code == 404
    assert r.headers["content-type"].startswith("application/json")


def test_mount_does_not_shadow_api_docs(client):
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200
