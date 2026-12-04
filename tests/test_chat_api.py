"""会话/消息接口骨架：建会话、无证据拒答、归属隔离。"""


def _headers(tokens, name="user_a"):
    return {"Authorization": tokens[name]}


def _create(client, tokens, ids):
    return client.post(
        f"/workspaces/{ids['wa']}/conversations",
        headers=_headers(tokens),
        json={"kb_ids": [ids["kb_a"]], "title": "测试会话"},
    )


def test_create_conversation(client, tokens, ids):
    response = _create(client, tokens, ids)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["workspace_id"] == ids["wa"]
    assert body["kb_ids"] == [ids["kb_a"]]
    assert body["user_id"] == ids["user_a"]


def test_no_evidence_returns_abstained(client, tokens, ids):
    conversation = _create(client, tokens, ids).json()
    response = client.post(
        f"/conversations/{conversation['id']}/messages",
        headers=_headers(tokens),
        json={"content": "公司提供免费月球旅行吗？"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "abstained"
    assert body["message"]["citations"] == []
    assert "无法确认" in body["message"]["content"]


def test_other_user_cannot_read_conversation(client, tokens, ids):
    conversation = _create(client, tokens, ids).json()
    response = client.get(
        f"/conversations/{conversation['id']}/messages",
        headers=_headers(tokens, "user_b"),
    )
    assert response.status_code == 404


def test_cross_workspace_create_is_404(client, tokens, ids):
    response = client.post(
        f"/workspaces/{ids['wa']}/conversations",
        headers=_headers(tokens, "user_b"),
        json={"kb_ids": [ids["kb_a"]]},
    )
    assert response.status_code == 404
