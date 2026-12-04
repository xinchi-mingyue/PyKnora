"""已删除文档的旧回答：读取侧隐藏（Day03 遗留补齐，范围有意收窄）。

规则：回答引用的证据里有一份文档**已被删除**，这条回答对所有人显示为固定提示，
引用清空、`withdrawn=true`。文档只是更新了新版本的，不受影响。

守四件事：
1. 删文档后旧回答不再泄露原文；
2. **更新文档不会误伤**：这是最大的风险点——版本行还在就不算删除；
3. 引用多段证据、只删其中一段，整条回答隐藏；
4. 只改读取不改库；撤权仍然优先（404），不会因为"已隐藏"就变成 200。
"""

from __future__ import annotations

from uuid import uuid4

import psycopg

from app.services.chat import WITHDRAWN_MESSAGE
from tests import test_history_reauth as reauth
from tests.conftest import _dsn
from tests.test_history_reauth import MARKER, _ask

# 夹具复用：直接 import 名字会被 ruff 判成与下面的同名参数重复定义
team = reauth.team

DOC_V2 = f"# {MARKER}\n\n差旅报销制度：住宿报销上限为每天 800 元，需提供发票。"


def _doc_id(client, team: dict) -> str:
    listing = client.get(
        f"/workspaces/{team['wid']}/knowledge-bases/{team['kid']}/documents",
        headers=team["owner"],
    )
    assert listing.status_code == 200, listing.text
    return listing.json()[0]["document_id"]


def _assistant(items: list[dict]) -> dict:
    return next(item for item in items if item["role"] == "assistant")


def _history(client, team: dict, cid: str) -> dict:
    response = client.get(f"/conversations/{cid}/messages", headers=team["viewer"])
    assert response.status_code == 200, response.text
    return response


def _stored_content(cid: str) -> str:
    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT content FROM messages WHERE conversation_id = %s AND role = 'assistant'",
            (cid,),
        )
        return cur.fetchone()[0]


def test_deleted_document_hides_old_answer(client, team):
    cid = _ask(client, team["viewer"], team["wid"], team["kid"])
    before = _assistant(_history(client, team, cid).json()["items"])
    assert MARKER in before["content"] and len(before["citations"]) == 1
    assert before["withdrawn"] is False

    deleted = client.delete(
        f"/documents/{_doc_id(client, team)}", headers=team["owner"]
    )
    assert deleted.status_code == 204, deleted.text

    response = _history(client, team, cid)
    items = response.json()["items"]
    answer = _assistant(items)
    assert answer["content"] == WITHDRAWN_MESSAGE
    assert answer["citations"] == []
    assert answer["withdrawn"] is True
    assert MARKER not in response.text  # 整个响应里都不再有旧回答的原文
    # 用户自己的提问不受影响
    question = next(item for item in items if item["role"] == "user")
    assert question["withdrawn"] is False and "住宿报销上限" in question["content"]


def test_updating_document_does_not_hide_old_answer(client, team):
    """给文档追加新版本：旧回答引用的是旧版本，版本行还在，不算删除。"""
    cid = _ask(client, team["viewer"], team["wid"], team["kid"])
    original = _assistant(_history(client, team, cid).json()["items"])["content"]
    old_version = _assistant(_history(client, team, cid).json()["items"])["citations"][
        0
    ]["document_version_id"]

    added = client.post(
        f"/documents/{_doc_id(client, team)}/versions",
        headers=team["owner"],
        json={"filename": "差旅.md", "content": DOC_V2},
    )
    assert added.status_code == 202, added.text

    answer = _assistant(_history(client, team, cid).json()["items"])
    assert answer["withdrawn"] is False
    assert answer["content"] == original
    assert answer["citations"][0]["document_version_id"] == old_version


def test_one_deleted_evidence_hides_whole_answer(client, team):
    """回答引用两份文档，只删其中一份：整条回答隐藏（正文混在一起，无法只去掉一部分）。"""
    wid, owner = team["wid"], team["owner"]
    other = client.post(
        f"/workspaces/{wid}/knowledge-bases/{team['kid']}/documents",
        headers=owner,
        json={
            "filename": "考勤.md",
            "content": f"# {MARKER}\n\n考勤制度：迟到扣除当月奖金 50 元。",
        },
    ).json()
    assert other["status"] == "ready", other
    other_doc = other["document_id"]

    cid = _ask(client, team["viewer"], wid, team["kid"])
    message_id = _assistant(_history(client, team, cid).json()["items"])["id"]
    # 直接补一条引用记录：stub 只会引用 E1，这里要的是"一条回答引用两份文档"
    with psycopg.connect(_dsn(), autocommit=True) as db:
        chunk = db.execute(
            "SELECT id::text FROM indexed_chunks WHERE document_version_id = %s LIMIT 1",
            (other["version_id"],),
        ).fetchone()[0]
        db.execute(
            """
            INSERT INTO message_citations
                (message_id, chunk_id, document_version_id, start_offset, end_offset, quote_hash)
            VALUES (%s, %s, %s, 0, 10, 'test-hash')
            """,
            (message_id, chunk, other["version_id"]),
        )
    assert (
        len(_assistant(_history(client, team, cid).json()["items"])["citations"]) == 2
    )

    assert client.delete(f"/documents/{other_doc}", headers=owner).status_code == 204

    answer = _assistant(_history(client, team, cid).json()["items"])
    assert answer["withdrawn"] is True
    assert answer["citations"] == []


def test_revocation_still_wins_over_withdrawal(client, team):
    """撤权 + 删除叠加：仍然是 404，不会因为"已隐藏"就放成 200。"""
    cid = _ask(client, team["viewer"], team["wid"], team["kid"])
    assert (
        client.delete(
            f"/documents/{_doc_id(client, team)}", headers=team["owner"]
        ).status_code
        == 204
    )
    removed = client.delete(
        f"/workspaces/{team['wid']}/members/{team['viewer_id']}", headers=team["owner"]
    )
    assert removed.status_code == 204

    response = client.get(f"/conversations/{cid}/messages", headers=team["viewer"])
    assert response.status_code == 404
    assert MARKER not in response.text


def test_withdrawal_does_not_modify_stored_rows(client, team):
    """只改读取：库里的正文与引用记录原样保留。"""
    cid = _ask(client, team["viewer"], team["wid"], team["kid"])
    stored_before = _stored_content(cid)
    assert (
        client.delete(
            f"/documents/{_doc_id(client, team)}", headers=team["owner"]
        ).status_code
        == 204
    )

    assert _assistant(_history(client, team, cid).json()["items"])["withdrawn"] is True
    assert _stored_content(cid) == stored_before
    with psycopg.connect(_dsn()) as db, db.cursor() as cur:
        cur.execute("SELECT count(*) FROM message_citations")
        assert cur.fetchone()[0] >= 1


def test_new_answers_are_not_affected(client, team):
    """没删任何文档时，新回答与历史都正常带引用。"""
    cid = _ask(client, team["viewer"], team["wid"], team["kid"])
    again = client.post(
        f"/conversations/{cid}/messages",
        headers=team["viewer"],
        json={"content": "住宿报销上限"},
    )
    assert again.status_code == 200
    assert again.json()["status"] == "completed"
    assert len(again.json()["message"]["citations"]) == 1

    answers = [
        i
        for i in _history(client, team, cid).json()["items"]
        if i["role"] == "assistant"
    ]
    assert len(answers) == 2
    assert all(a["withdrawn"] is False for a in answers)


def test_find_deleted_versions_treats_unknown_ids_as_deleted(client, team):
    from app.repositories import chat as chat_repo

    with psycopg.connect(_dsn()) as db:
        assert chat_repo.find_deleted_versions(db, []) == set()
        # 不存在的版本 ID 与非法 UUID 都算"已删除"：对读者是一回事
        ghost = str(uuid4())
        assert chat_repo.find_deleted_versions(db, ["not-a-uuid", ghost]) == {
            "not-a-uuid",
            ghost,
        }
        existing = _assistant(
            _history(
                client, team, _ask(client, team["viewer"], team["wid"], team["kid"])
            ).json()["items"]
        )["citations"][0]["document_version_id"]
        assert chat_repo.find_deleted_versions(db, [existing]) == set()


def test_sync_endpoint_shape_unchanged(client, team):
    """同步接口的响应里没有 withdrawn 字段：这次只动了列历史消息。"""
    response = client.post(
        f"/conversations/{_ask(client, team['viewer'], team['wid'], team['kid'])}/messages",
        headers=team["viewer"],
        json={"content": "住宿报销上限"},
    )
    assert set(response.json()["message"]) == {"id", "content", "citations"}
