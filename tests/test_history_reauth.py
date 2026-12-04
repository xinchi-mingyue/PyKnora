"""SAFE-07：撤权后历史消息不可读（AC-02：无权限用户读取 → 拒绝，不泄露文本）。

背景：会话是"当时有权"时建的。`GET /conversations/{cid}/messages` 过去只校验
"这个会话是不是你的"，被移出工作区的人仍然是会话的主人，照样能读到
当初基于那个工作区资料生成的回答。

这组用例守三件事：
1. 撤权后列历史消息是 404，响应体里没有旧回答的任何文字；
2. 发新问题同样 404（这个入口早就有复查，这里只是防回归）；
3. 误伤检查：一直有权限的人不受影响；恢复权限后又能读。
"""

from __future__ import annotations

from uuid import uuid4

import psycopg
import pytest

from tests.conftest import _dsn

MARKER = "旧回答正文标记-撤权后不得出现"
# 标记放在开头：stub 只复述第一条证据的前 40 个字，放后面的话回答里看不到它
DOC = f"# {MARKER}\n\n差旅报销制度：一线城市住宿报销上限为每天 600 元。"
# 默认检索是整句匹配：问题必须是文档里出现过的连续文字，否则门控直接拒答
QUESTION = "住宿报销上限"


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def team(client):
    """owner（admin）建工作区与知识库并上传一份文档；viewer 被拉进来提问。"""

    def _register(key: str) -> dict:
        email = f"{key}-{uuid4().hex[:8]}@example.com"
        response = client.post(
            "/auth/register",
            json={"email": email, "password": "strong-enough-pw", "display_name": key},
        )
        assert response.status_code == 201, response.text
        return response.json()

    owner, viewer = _register("owner"), _register("viewer")
    owner_headers = _bearer(owner["token"])
    workspace = client.post(
        "/workspaces", headers=owner_headers, json={"name": "撤权测试"}
    )
    assert workspace.status_code == 201, workspace.text
    wid = workspace.json()["workspace_id"]

    kb = client.post(
        f"/workspaces/{wid}/knowledge-bases",
        headers=owner_headers,
        json={"name": "制度库"},
    )
    assert kb.status_code == 201, kb.text
    kid = kb.json()["id"]
    uploaded = client.post(
        f"/workspaces/{wid}/knowledge-bases/{kid}/documents",
        headers=owner_headers,
        json={"filename": "差旅.md", "content": DOC},
    )
    assert uploaded.status_code == 202, uploaded.text
    assert uploaded.json()["status"] == "ready", uploaded.text

    invited = client.post(
        f"/workspaces/{wid}/members",
        headers=owner_headers,
        json={"email": viewer["user"]["email"], "role": "contributor"},
    )
    assert invited.status_code == 201, invited.text
    return {
        "wid": wid,
        "kid": kid,
        "owner": owner_headers,
        "viewer": _bearer(viewer["token"]),
        "viewer_id": viewer["user"]["user_id"],
        "viewer_email": viewer["user"]["email"],
    }


def _ask(client, headers: dict, wid: str, kid: str) -> str:
    """viewer 提一个问题，返回会话 ID；并断言确实生成了一条带正文的回答。"""
    conversation = client.post(
        f"/workspaces/{wid}/conversations", headers=headers, json={"kb_ids": [kid]}
    )
    assert conversation.status_code == 201, conversation.text
    cid = conversation.json()["id"]
    answer = client.post(
        f"/conversations/{cid}/messages", headers=headers, json={"content": QUESTION}
    )
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "completed", answer.text
    assert MARKER in answer.json()["message"]["content"]
    return cid


def _listed(client, headers: dict, cid: str):
    return client.get(f"/conversations/{cid}/messages", headers=headers)


def _revoke(client, team: dict) -> None:
    removed = client.delete(
        f"/workspaces/{team['wid']}/members/{team['viewer_id']}", headers=team["owner"]
    )
    assert removed.status_code == 204, removed.text


def test_revoked_member_cannot_read_history(client, team):
    cid = _ask(client, team["viewer"], team["wid"], team["kid"])
    assert _listed(client, team["viewer"], cid).status_code == 200  # 撤权前可读

    _revoke(client, team)

    response = _listed(client, team["viewer"], cid)
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"
    body = response.text
    assert MARKER not in body
    assert "差旅" not in body
    assert "600" not in body


def test_revoked_member_cannot_ask_again(client, team):
    """发新问题的入口早就有复查：防止有人改回去。"""
    cid = _ask(client, team["viewer"], team["wid"], team["kid"])
    _revoke(client, team)

    response = client.post(
        f"/conversations/{cid}/messages",
        headers=team["viewer"],
        json={"content": QUESTION},
    )
    assert response.status_code == 404
    assert MARKER not in response.text


def test_restoring_access_restores_history(client, team):
    cid = _ask(client, team["viewer"], team["wid"], team["kid"])
    _revoke(client, team)
    assert _listed(client, team["viewer"], cid).status_code == 404

    readded = client.post(
        f"/workspaces/{team['wid']}/members",
        headers=team["owner"],
        json={"email": team["viewer_email"], "role": "reader"},
    )
    assert readded.status_code == 201, readded.text

    response = _listed(client, team["viewer"], cid)
    assert response.status_code == 200
    assert any(MARKER in item.get("content", "") for item in response.json()["items"])


def test_member_who_keeps_access_is_unaffected(client, team):
    _ask(client, team["viewer"], team["wid"], team["kid"])
    _revoke(client, team)

    # owner 一直有权限：他自己建的会话照常可读（他不是这个会话的主人，所以用新会话）
    own = client.post(
        f"/workspaces/{team['wid']}/conversations",
        headers=team["owner"],
        json={"kb_ids": [team["kid"]]},
    ).json()["id"]
    client.post(
        f"/conversations/{own}/messages",
        headers=team["owner"],
        json={"content": QUESTION},
    )
    response = _listed(client, team["owner"], own)
    assert response.status_code == 200
    assert any(MARKER in item.get("content", "") for item in response.json()["items"])


def test_deleted_kb_hides_history_for_its_owner(client, team):
    """知识库被删：会话的主人自己也读不到基于它生成的旧回答（与发新问题同口径）。"""
    cid = _ask(client, team["viewer"], team["wid"], team["kid"])
    assert (
        client.delete(
            f"/workspaces/{team['wid']}/knowledge-bases/{team['kid']}",
            headers=team["owner"],
        ).status_code
        == 204
    )

    response = _listed(client, team["viewer"], cid)
    assert response.status_code == 404
    assert MARKER not in response.text


def test_conversation_binding_two_kbs_fails_when_one_is_gone(client, team):
    """会话绑了两个库，其中一个被删：整个会话按 404，不返回"剩一半"的历史。"""
    wid, owner = team["wid"], team["owner"]
    second = client.post(
        f"/workspaces/{wid}/knowledge-bases", headers=owner, json={"name": "第二库"}
    ).json()["id"]
    conversation = client.post(
        f"/workspaces/{wid}/conversations",
        headers=team["viewer"],
        json={"kb_ids": [team["kid"], second]},
    )
    assert conversation.status_code == 201, conversation.text
    cid = conversation.json()["id"]
    client.post(
        f"/conversations/{cid}/messages",
        headers=team["viewer"],
        json={"content": QUESTION},
    )
    assert _listed(client, team["viewer"], cid).status_code == 200

    assert (
        client.delete(
            f"/workspaces/{wid}/knowledge-bases/{second}", headers=owner
        ).status_code
        == 204
    )

    response = _listed(client, team["viewer"], cid)
    assert response.status_code == 404
    assert MARKER not in response.text


def test_non_owner_still_gets_404(client, tokens, team):
    """会话归属校验没有被权限复查取代：别人就算有权限也读不到这个会话。"""
    cid = _ask(client, team["viewer"], team["wid"], team["kid"])
    outsider = {"Authorization": f"Bearer {_token_for(client, team)}"}
    response = _listed(client, outsider, cid)
    assert response.status_code == 404
    assert MARKER not in response.text


def _token_for(client, team: dict) -> str:
    """再注册一个与该工作区无关的用户。"""
    response = client.post(
        "/auth/register",
        json={
            "email": f"outsider-{uuid4().hex[:8]}@example.com",
            "password": "strong-enough-pw",
        },
    )
    return response.json()["token"]


def test_history_rows_are_not_modified_by_the_check(client, team):
    """复查只拦读取，不改库：撤权前后，库里的消息行数与正文完全一致。"""
    cid = _ask(client, team["viewer"], team["wid"], team["kid"])

    def _rows():
        with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
            cur.execute(
                "SELECT role, content FROM messages WHERE conversation_id = %s ORDER BY created_at",
                (cid,),
            )
            return cur.fetchall()

    before = _rows()
    _revoke(client, team)
    assert _listed(client, team["viewer"], cid).status_code == 404
    assert _rows() == before
    assert len(before) == 2
