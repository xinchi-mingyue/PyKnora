"""M1-2 拒答：无证据、证据不足、无权限、伪造引用 → abstained/404，且不带业务数字。"""

import psycopg
import pytest

from app.services import chat as chat_service
from app.services.chat_gateway import ABSTAIN_MESSAGE
from tests.conftest import A_TEXT, _dsn


def _db_ready() -> bool:
    try:
        with psycopg.connect(_dsn(), connect_timeout=2):
            return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(
    not _db_ready(), reason="需要 PostgreSQL（docker compose up -d + 003 迁移）"
)


def _auth(tokens):
    return {"Authorization": tokens["user_a"]}


def _create(client, tokens, ids):
    response = client.post(
        f"/workspaces/{ids['wa']}/conversations",
        headers=_auth(tokens),
        json={"kb_ids": [ids["kb_a"]]},
    )
    assert response.status_code == 201, response.text
    return response.json()


def _ask(client, tokens, conversation_id, content):
    return client.post(
        f"/conversations/{conversation_id}/messages",
        headers=_auth(tokens),
        json={"content": content},
    )


def test_no_evidence_returns_abstained(client, tokens, ids):
    conversation = _create(client, tokens, ids)
    response = _ask(client, tokens, conversation["id"], "公司提供免费月球旅行吗？")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "abstained"
    assert body["message"]["content"] == ABSTAIN_MESSAGE
    assert body["message"]["citations"] == []
    assert body["usage"]["evidence_count"] == 0
    # 拒答不能夹带任何业务数字
    assert "500" not in body["message"]["content"]


def test_forged_citation_is_dropped_and_abstains(client, tokens, ids, monkeypatch):
    """模型输出越界编号 [E9]：丢弃后没有有效引用，整体降级为拒答。"""
    monkeypatch.setenv("CHAT_PROVIDER", "stub")
    monkeypatch.setenv("STUB_CITATION", "E9")
    conversation = _create(client, tokens, ids)
    response = _ask(client, tokens, conversation["id"], "住宿报销上限")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "abstained"
    assert body["message"]["content"] == ABSTAIN_MESSAGE
    assert body["message"]["citations"] == []
    # 必须真的检索到证据，才能证明是"引用校验失败"而不是"一开始就无命中"
    assert body["usage"]["evidence_count"] > 0


def test_insufficient_evidence_returns_abstained(client, tokens, ids, monkeypatch):
    """命中片段，但问句里的金额在片段中不存在 → 门控判 INSUFFICIENT。"""
    hit = {
        "kb_id": ids["kb_a"],
        "workspace_id": ids["wa"],
        "chunk_id": ids["chunk_a"],
        "document_id": ids["doc_a"],
        "document_version_id": ids["ver_a"],
        "document_name": "差旅报销制度",
        "content": A_TEXT,
        "source_position": None,
        "score": None,
    }
    monkeypatch.setattr(chat_service, "_retrieve", lambda *args, **kwargs: [hit])
    conversation = _create(client, tokens, ids)
    response = _ask(client, tokens, conversation["id"], "住宿报销上限是 800 元吗？")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "abstained"
    assert body["message"]["content"] == ABSTAIN_MESSAGE
    assert body["message"]["citations"] == []
    assert body["usage"]["evidence_count"] == 1
    assert body["usage"]["gate_reason"] == "MISSING_KEY_FACT"


def test_other_user_cannot_open_conversation(client, tokens, ids):
    """B 打开 / 向 A 的会话提问 → 404，不返回任何消息内容。"""
    conversation = _create(client, tokens, ids)
    headers_b = {"Authorization": tokens["user_b"]}

    opened = client.get(
        f"/conversations/{conversation['id']}/messages", headers=headers_b
    )
    assert opened.status_code == 404, opened.text
    assert A_TEXT not in opened.text

    asked = client.post(
        f"/conversations/{conversation['id']}/messages",
        headers=headers_b,
        json={"content": "住宿报销上限"},
    )
    assert asked.status_code == 404, asked.text
    assert A_TEXT not in asked.text


def test_run_status_matches_abstain(client, tokens, ids):
    conversation = _create(client, tokens, ids)
    response = _ask(client, tokens, conversation["id"], "公司提供免费月球旅行吗？")
    assert response.status_code == 200, response.text
    body = response.json()

    run = client.get(f"/agent-runs/{body['run_id']}", headers=_auth(tokens))
    assert run.status_code == 200, run.text
    assert run.json()["status"] == "abstained"
    assert run.json()["finished_at"] is not None
