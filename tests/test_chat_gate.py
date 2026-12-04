"""门控端到端（需要数据库）：`mode` 与阈值真的作用在聊天接口上。

为什么单独一个文件：
`test_evidence_gate.py` 是手工传 `score` 的纯单元测试，证明不了"检索分数真的
从 SQL 一路走到了门控"。组长在 Day03 交接计划里明确要求补这一条：
设置 `CHAT_RETRIEVAL_MODE=trgm`、`EVIDENCE_MIN_SCORE=0.99`，断言聊天返回
`abstained`、`citations=[]`、固定拒答文案。

前置条件：数据库已应用 `migrations/004_day03_trgm.sql`（CI 会按 `migrations/*.sql`
全量执行；本地库没装 pg_trgm 时本用例会失败，属于环境问题，不是代码问题）。
"""

from app.services.chat_gateway import ABSTAIN_MESSAGE


def _create_conversation(client, tokens, ids) -> str:
    response = client.post(
        f"/workspaces/{ids['wa']}/conversations",
        headers={"Authorization": tokens["user_a"]},
        json={"kb_ids": [ids["kb_a"]]},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def test_low_score_gate_abstains_end_to_end(client, tokens, ids, monkeypatch):
    """检索有命中（evidence_count > 0）但分数低于阈值 → 门控拒答，且不带引用。"""
    monkeypatch.setenv("CHAT_RETRIEVAL_MODE", "trgm")
    monkeypatch.setenv("EVIDENCE_MIN_SCORE", "0.99")

    conversation_id = _create_conversation(client, tokens, ids)
    response = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Authorization": tokens["user_a"]},
        json={"content": "员工出差住宿的报销上限是多少元？"},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["usage"]["retrieval_mode"] == "trgm"
    # 有命中才能证明"低分"这条路真的走到了（否则只是无证据）
    assert body["usage"]["evidence_count"] > 0, body
    assert body["usage"]["gate_reason"] == "LOW_SCORE"
    assert body["status"] == "abstained"
    assert body["message"]["content"] == ABSTAIN_MESSAGE
    assert body["message"]["citations"] == []


def test_keyword_mode_keeps_working_without_score(client, tokens, ids, monkeypatch):
    """不设阈值、走 keyword：没有分数也不能因此拒答（旧行为保持不变）。"""
    monkeypatch.delenv("CHAT_RETRIEVAL_MODE", raising=False)
    monkeypatch.delenv("EVIDENCE_MIN_SCORE", raising=False)

    conversation_id = _create_conversation(client, tokens, ids)
    response = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Authorization": tokens["user_a"]},
        json={"content": "差旅报销制度"},
    )

    body = response.json()
    assert body["usage"]["retrieval_mode"] == "keyword"
    # keyword 用整句 ILIKE，这个短词能命中；没有分数时门控不按分数拦
    assert body["status"] == "completed", body
    assert body["message"]["citations"]
