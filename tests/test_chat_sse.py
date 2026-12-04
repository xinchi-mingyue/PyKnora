"""Day04 SSE 事件流与取消（契约 B2–B8）。

覆盖：
- SSE-01 正常问答：run_started → token* → citation* → run_completed，终态恰好一次、id 递增
- SSE-02 模型中途异常：run_failed（dependency_unavailable），已生成文字保留
- SSE-03 取消：直接驱动生成器 → run_cancelled，`GET /agent-runs/{id}` 为 cancelled
- SSE-04 断网后可查终态：终态事件发出前已落库，事后查询得到 completed
- 兼容：stream=true 但缺 `Accept: text/event-stream` 时仍返回同步 JSON

事件解析按线上格式：`id: N` / `event:` / `data: <单行 JSON>` / 空行。
"""

import json

import psycopg

from app.auth.identity import Principal
from app.services import chat as chat_service
from app.services.chat_gateway import ABSTAIN_MESSAGE
from tests.conftest import _dsn

# ---------------------------------------------------------------- 工具


def _exec(sql: str, params: tuple = ()) -> list:
    with psycopg.connect(_dsn(), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return list(cur.fetchall()) if cur.description is not None else []


def _chunk_hit(ids) -> dict:
    """按 conftest 的 chunk_a 造一条检索候选（内容/版本/归属查库）。"""
    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT ic.content, ic.source_position,
                   ic.document_version_id::text,
                   dv.document_id::text, d.workspace_id::text, d.logical_name
              FROM indexed_chunks ic
              JOIN document_versions dv ON dv.id = ic.document_version_id
              JOIN documents d          ON d.id = dv.document_id
             WHERE ic.id = %s::uuid
            """,
            (ids["chunk_a"],),
        )
        content, position, version_id, doc_id, ws_id, name = cur.fetchone()
    return {
        "kb_id": ids["kb_a"],
        "workspace_id": ws_id,
        "chunk_id": ids["chunk_a"],
        "document_id": doc_id,
        "document_version_id": version_id,
        "document_name": name,
        "content": content,
        "source_position": position,
        "score": None,
    }


def _create_conversation(client, tokens, ids) -> str:
    response = client.post(
        f"/workspaces/{ids['wa']}/conversations",
        headers={"Authorization": tokens["user_a"]},
        json={"kb_ids": [ids["kb_a"]]},
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _stream(client, tokens, conversation_id: str, content: str):
    return client.post(
        f"/conversations/{conversation_id}/messages",
        headers={
            "Authorization": tokens["user_a"],
            "Accept": "text/event-stream",
        },
        json={"content": content, "stream": True},
    )


def _parse_sse(text: str) -> list[dict]:
    events = []
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        item: dict = {"data": {}}
        for line in block.splitlines():
            if line.startswith("id: "):
                item["id"] = int(line[4:])
            elif line.startswith("event: "):
                item["event"] = line[7:]
            elif line.startswith("data: "):
                item["data"] = json.loads(line[6:])
        events.append(item)
    return events


class _FailingGateway:
    name = "stub"

    def generate(self, question, evidences):  # pragma: no cover - 只走 iter_tokens
        return "x"

    def iter_tokens(self, question, evidences):
        yield "部分"
        raise RuntimeError("gateway boom")


class _SlowGateway:
    """产出很多 token，便于在流中间注入取消。"""

    name = "stub"

    def generate(self, question, evidences):  # pragma: no cover
        return "x"

    def iter_tokens(self, question, evidences):
        for index in range(40):
            yield f"片段{index}"


# ---------------------------------------------------------------- SSE-01


def test_sse_normal_stream_events_and_single_terminal(client, tokens, ids, monkeypatch):
    hit = _chunk_hit(ids)
    monkeypatch.setattr(chat_service, "_retrieve", lambda *a, **k: [hit])

    conversation_id = _create_conversation(client, tokens, ids)
    response = _stream(
        client, tokens, conversation_id, "员工出差住宿的报销上限是多少元？"
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(response.text)

    assert events[0]["event"] == "run_started"
    assert events[0]["data"]["run_id"]
    assert events[0]["data"]["budget"] == {
        "max_duration_seconds": 90,
        "max_output_tokens": 2048,
        "max_evidence": 8,
    }
    assert [e["id"] for e in events] == list(range(1, len(events) + 1))

    tokens_ = [e for e in events if e["event"] == "token"]
    citations = [e for e in events if e["event"] == "citation"]
    terminal = events[-1]
    assert tokens_, "正常回答必须有 token 事件"
    assert citations, "正常回答必须有 citation 事件"
    assert terminal["event"] == "run_completed"
    assert terminal["data"]["status"] == "completed"
    assert terminal["data"]["usage"]["provider"] == "stub"
    # 终态唯一且之后无 token
    assert [e["event"] for e in events].count("run_completed") == 1
    assert not any(e["event"] == "token" for e in events[events.index(terminal) + 1 :])
    # 引用事件：chunk_id 才是打开入参
    citation = citations[0]["data"]
    assert citation["chunk_id"] == ids["chunk_a"]
    assert citation["citation_id"]
    assert citation["evidence_rank"] == 1
    assert citation["title"]


def test_sse_completed_run_is_queryable(client, tokens, ids, monkeypatch):
    """SSE-04 基础：终态事件发出前已落库，事后查询得到 completed。"""
    hit = _chunk_hit(ids)
    monkeypatch.setattr(chat_service, "_retrieve", lambda *a, **k: [hit])

    conversation_id = _create_conversation(client, tokens, ids)
    events = _parse_sse(
        _stream(
            client, tokens, conversation_id, "员工出差住宿的报销上限是多少元？"
        ).text
    )
    run_id = events[-1]["data"]["run_id"]

    response = client.get(
        f"/agent-runs/{run_id}", headers={"Authorization": tokens["user_a"]}
    )
    assert response.status_code == 200
    assert response.json()["status"] == "completed"


# ---------------------------------------------------------------- SSE-02


def test_sse_abstain_sends_fixed_message_without_citation(
    client, tokens, ids, monkeypatch
):
    monkeypatch.setattr(chat_service, "_retrieve", lambda *a, **k: [])

    conversation_id = _create_conversation(client, tokens, ids)
    events = _parse_sse(
        _stream(client, tokens, conversation_id, "公司提供免费月球旅行吗？").text
    )

    assert events[-1]["event"] == "run_completed"
    assert events[-1]["data"]["status"] == "abstained"
    assert not any(e["event"] == "citation" for e in events)
    token_texts = [e["data"]["text"] for e in events if e["event"] == "token"]
    assert token_texts == [ABSTAIN_MESSAGE]


def test_sse_gateway_failure_emits_run_failed(client, tokens, ids, monkeypatch):
    hit = _chunk_hit(ids)
    monkeypatch.setattr(chat_service, "_retrieve", lambda *a, **k: [hit])
    monkeypatch.setattr(chat_service, "get_gateway", lambda: _FailingGateway())

    conversation_id = _create_conversation(client, tokens, ids)
    events = _parse_sse(
        _stream(
            client, tokens, conversation_id, "员工出差住宿的报销上限是多少元？"
        ).text
    )

    terminal = events[-1]
    assert terminal["event"] == "run_failed"
    assert terminal["data"]["error"]["code"] == "dependency_unavailable"
    token_texts = [e["data"]["text"] for e in events if e["event"] == "token"]
    assert token_texts == ["部分"]  # 已生成文字保留

    run = client.get(
        f"/agent-runs/{terminal['data']['run_id']}",
        headers={"Authorization": tokens["user_a"]},
    ).json()
    assert run["status"] == "failed"
    assert run["error_code"] == "dependency_unavailable"


# ---------------------------------------------------------------- SSE-03


def test_cancel_stops_stream_and_persists_cancelled(client, tokens, ids, monkeypatch):
    """直接驱动生成器（不走 HTTP 轮询），在第一个 token 后注入取消。"""
    hit = _chunk_hit(ids)
    monkeypatch.setattr(chat_service, "_retrieve", lambda *a, **k: [hit])

    conversation_id = _create_conversation(client, tokens, ids)
    conn = psycopg.connect(_dsn(), autocommit=True)
    try:
        events = chat_service.stream_events(
            conn,
            conversation_id=conversation_id,
            content="员工出差住宿的报销上限是多少元？",
            principal=Principal(user_id=ids["user_a"]),
            gateway=_SlowGateway(),
        )
        iterator = iter(events)
        started = next(iterator)
        assert started.type == "run_started"
        run_id = started.data["run_id"]

        first_token = next(iterator)
        assert first_token.type == "token"

        chat_service.request_cancel(run_id)
        rest = list(iterator)

        assert rest[-1].type == "run_cancelled"
        assert rest[-1].data["status"] == "cancelled"
        assert not any(event.type == "token" for event in rest)
    finally:
        conn.close()

    run = client.get(
        f"/agent-runs/{run_id}", headers={"Authorization": tokens["user_a"]}
    ).json()
    assert run["status"] == "cancelled"


# ---------------------------------------------------------------- 兼容性


def test_stream_true_without_accept_header_falls_back_to_json(
    client, tokens, ids, monkeypatch
):
    hit = _chunk_hit(ids)
    monkeypatch.setattr(chat_service, "_retrieve", lambda *a, **k: [hit])

    conversation_id = _create_conversation(client, tokens, ids)
    response = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Authorization": tokens["user_a"]},
        json={"content": "员工出差住宿的报销上限是多少元？", "stream": True},
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    body = response.json()
    assert body["status"] == "completed"
    assert body["message"]["citations"]
