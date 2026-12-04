"""SAFE-09：超时 / 次数预算（FR-008「执行上限」）。

在此之前 `run_started.budget` 只是展示常量：生成循环里除了取消标志什么都不查。
这组用例守四件事：

1. 三个上限各自真的会停：输出量、时长、证据数；
2. 停下之后状态对得上：运行 timed_out、消息 timed_out、SSE 发 budget_exceeded 且不可重试；
3. 终态仍然恰好一次，已生成的文字不丢；
4. 取消优先于预算：用户主动停下时，即使同时超了预算，也记成"已取消"。

预算全部通过参数或环境变量调小，不靠真的等 90 秒。
"""

from __future__ import annotations

import time

import psycopg

from app.auth.identity import Principal
from app.services import chat as chat_service
from app.services.chat import RunBudget
from tests.conftest import _dsn
from tests.test_chat_sse import _chunk_hit, _create_conversation, _parse_sse, _stream

TERMINALS = ("run_completed", "run_failed", "run_cancelled")
QUESTION = "员工出差住宿的报销上限是多少元？"


class _ManyPieces:
    """产出很多片段，让输出量上限能被触发。"""

    name = "stub"

    def __init__(self, count: int = 40, delay: float = 0.0) -> None:
        self.count = count
        self.delay = delay
        self.seen_evidence: list[int] = []

    def generate(self, question, evidences):  # pragma: no cover - 只走 iter_tokens
        return "x"

    def iter_tokens(self, question, evidences):
        self.seen_evidence.append(len(evidences))
        for index in range(self.count):
            if self.delay:
                time.sleep(self.delay)
            yield f"片{index}"


def _run(client, tokens, ids, monkeypatch, hits, gateway, budget):
    """直接驱动事件流，返回 (events, run_id)。"""
    monkeypatch.setattr(chat_service, "_retrieve", lambda *a, **k: list(hits))
    conversation_id = _create_conversation(client, tokens, ids)
    conn = psycopg.connect(_dsn(), autocommit=True)
    try:
        events = list(
            chat_service.stream_events(
                conn,
                conversation_id=conversation_id,
                content=QUESTION,
                principal=Principal(user_id=ids["user_a"]),
                gateway=gateway,
                budget=budget,
            )
        )
    finally:
        conn.close()
    return events, events[0].data["run_id"], conversation_id


def _terminal(events):
    tails = [event for event in events if event.type in TERMINALS]
    assert len(tails) == 1, "终态必须恰好一次"
    assert tails[0] is events[-1], "终态之后不能再有事件"
    return tails[0]


def _run_row(run_id: str) -> tuple:
    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, error_code, usage FROM agent_runs WHERE id = %s", (run_id,)
        )
        return cur.fetchone()


def _assistant_messages(conversation_id: str) -> list[tuple]:
    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT content, status FROM messages"
            " WHERE conversation_id = %s AND role = 'assistant' ORDER BY created_at",
            (conversation_id,),
        )
        return cur.fetchall()


def _assert_timed_out(events, run_id, conversation_id, limit: str, expected_text: str):
    terminal = _terminal(events)
    assert terminal.type == "run_failed"
    error = terminal.data["error"]
    assert error["code"] == "budget_exceeded"
    assert error["retryable"] is False
    assert error["limit"] == limit
    assert "上限" in error["message"]

    status, error_code, usage = _run_row(run_id)
    assert status == "timed_out"
    assert error_code == "budget_exceeded"
    assert usage["budget_exceeded"] == limit

    content, message_status = _assistant_messages(conversation_id)[-1]
    assert message_status == "timed_out"
    assert content == expected_text  # 已生成的文字保留，不多不少


# ---------------------------------------------------------------- 输出量


def test_output_limit_stops_generation(client, tokens, ids, monkeypatch):
    events, run_id, conversation_id = _run(
        client,
        tokens,
        ids,
        monkeypatch,
        [_chunk_hit(ids)],
        _ManyPieces(40),
        RunBudget(max_output_tokens=3),
    )

    emitted = [e.data["text"] for e in events if e.type == "token"]
    assert emitted == ["片0", "片1", "片2"]  # 第 4 个片段没有发给客户端
    _assert_timed_out(events, run_id, conversation_id, "output_tokens", "片0片1片2")


def test_output_exactly_at_limit_is_not_a_timeout(client, tokens, ids, monkeypatch):
    """恰好用满上限、模型自己停了：是正常完成，不是超预算。"""
    events, run_id, _ = _run(
        client,
        tokens,
        ids,
        monkeypatch,
        [_chunk_hit(ids)],
        _ManyPieces(3),
        RunBudget(max_output_tokens=3),
    )

    terminal = _terminal(events)
    # 这个假网关的文本里没有 [E1] 引用标记，按契约降级为拒答——重点是**不是**超预算
    assert terminal.type == "run_completed"
    assert terminal.data["status"] == "abstained"
    status, error_code, _ = _run_row(run_id)
    assert (status, error_code) == ("abstained", None)
    # 拒答那条固定文案也是一个 token 事件，只数生成层产出的片段
    assert (
        len(
            [e for e in events if e.type == "token" and e.data["text"].startswith("片")]
        )
        == 3
    )


# ---------------------------------------------------------------- 时长


def test_duration_limit_stops_generation(client, tokens, ids, monkeypatch):
    gateway = _ManyPieces(40, delay=0.03)
    events, run_id, conversation_id = _run(
        client,
        tokens,
        ids,
        monkeypatch,
        [_chunk_hit(ids)],
        gateway,
        RunBudget(max_duration_seconds=0.12),
    )

    emitted = [e for e in events if e.type == "token"]
    assert 0 < len(emitted) < 40  # 确实提前停了，而不是跑完
    _assert_timed_out(
        events,
        run_id,
        conversation_id,
        "duration",
        "".join(e.data["text"] for e in emitted),
    )


def test_cancel_wins_over_budget(client, tokens, ids, monkeypatch):
    """取消与预算同时满足：记成已取消，不是超预算。"""
    monkeypatch.setattr(chat_service, "_retrieve", lambda *a, **k: [_chunk_hit(ids)])
    conversation_id = _create_conversation(client, tokens, ids)
    conn = psycopg.connect(_dsn(), autocommit=True)
    try:
        events = chat_service.stream_events(
            conn,
            conversation_id=conversation_id,
            content=QUESTION,
            principal=Principal(user_id=ids["user_a"]),
            gateway=_ManyPieces(40),
            # 输出上限 1：第 2 个片段前一定会触发；此时再叠加取消
            budget=RunBudget(max_output_tokens=1),
        )
        iterator = iter(events)
        run_id = next(iterator).data["run_id"]
        assert next(iterator).type == "token"
        chat_service.request_cancel(run_id)
        rest = list(iterator)
    finally:
        conn.close()

    assert rest[-1].type == "run_cancelled"
    assert rest[-1].data["status"] == "cancelled"
    assert _run_row(run_id)[0] == "cancelled"


# ---------------------------------------------------------------- 证据数


def test_evidence_limit_trims_before_generation(client, tokens, ids, monkeypatch):
    """证据超限：多出来的不进生成，运行照常完成，用量里记下丢了多少条。"""
    hit = _chunk_hit(ids)
    gateway = _ManyPieces(3)
    events, run_id, _ = _run(
        client, tokens, ids, monkeypatch, [hit] * 12, gateway, RunBudget(max_evidence=2)
    )

    assert gateway.seen_evidence == [2]  # 生成层只看到 2 条
    started = events[0].data
    assert started["budget"] == {
        "max_duration_seconds": 90,
        "max_output_tokens": 2048,
        "max_evidence": 2,
    }
    assert _run_row(run_id)[0] != "timed_out"


def test_evidence_dropped_is_recorded_in_usage(client, tokens, ids, monkeypatch):
    events, run_id, _ = _run(
        client,
        tokens,
        ids,
        monkeypatch,
        [_chunk_hit(ids)] * 12,
        _ManyPieces(3),
        RunBudget(max_evidence=2),
    )
    usage = _run_row(run_id)[2]
    assert usage["evidence_count"] == 2
    assert usage["evidence_dropped"] == 10


# ---------------------------------------------------------------- HTTP：SSE 与同步


def test_sse_reports_budget_exceeded_over_http(client, tokens, ids, monkeypatch):
    monkeypatch.setattr(chat_service, "_retrieve", lambda *a, **k: [_chunk_hit(ids)])
    monkeypatch.setenv("CHAT_BUDGET_MAX_OUTPUT_TOKENS", "2")
    conversation_id = _create_conversation(client, tokens, ids)

    response = _stream(client, tokens, conversation_id, QUESTION)

    assert response.status_code == 200, response.text
    events = _parse_sse(response.text)
    assert events[0]["data"]["budget"]["max_output_tokens"] == 2
    terminals = [e for e in events if e["event"] in TERMINALS]
    assert len(terminals) == 1
    assert terminals[0]["event"] == "run_failed"
    assert terminals[0]["data"]["error"]["code"] == "budget_exceeded"
    assert len([e for e in events if e["event"] == "token"]) == 2


def test_sync_endpoint_returns_timed_out_status(client, tokens, ids, monkeypatch):
    monkeypatch.setattr(chat_service, "_retrieve", lambda *a, **k: [_chunk_hit(ids)])
    monkeypatch.setenv("CHAT_BUDGET_MAX_OUTPUT_TOKENS", "2")
    conversation_id = _create_conversation(client, tokens, ids)

    response = client.post(
        f"/conversations/{conversation_id}/messages",
        headers={"Authorization": tokens["user_a"]},
        json={"content": QUESTION},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "timed_out"
    assert body["usage"]["error_code"] == "budget_exceeded"
    assert body["usage"]["budget_exceeded"] == "output_tokens"


def test_run_is_queryable_and_cannot_be_cancelled_after_timeout(
    client, tokens, ids, monkeypatch
):
    events, run_id, conversation_id = _run(
        client,
        tokens,
        ids,
        monkeypatch,
        [_chunk_hit(ids)],
        _ManyPieces(40),
        RunBudget(max_output_tokens=2),
    )
    _assert_timed_out(events, run_id, conversation_id, "output_tokens", "片0片1")

    shown = client.get(
        f"/agent-runs/{run_id}", headers={"Authorization": tokens["user_a"]}
    )
    assert shown.status_code == 200
    assert shown.json()["status"] == "timed_out"
    assert shown.json()["error_code"] == "budget_exceeded"

    # 已是终态：再取消是 409，不会把 timed_out 覆盖成 cancelled
    again = client.post(
        f"/agent-runs/{run_id}/cancel", headers={"Authorization": tokens["user_a"]}
    )
    assert again.status_code == 409
    assert _run_row(run_id)[0] == "timed_out"


# ---------------------------------------------------------------- 配置


def test_budget_defaults_match_contract():
    assert (
        RunBudget().as_dict()
        == chat_service.BUDGET
        == {
            "max_duration_seconds": 90,
            "max_output_tokens": 2048,
            "max_evidence": 8,
        }
    )


def test_budget_from_env_ignores_garbage_and_non_positive(monkeypatch):
    monkeypatch.setenv("CHAT_BUDGET_MAX_SECONDS", "abc")
    monkeypatch.setenv("CHAT_BUDGET_MAX_OUTPUT_TOKENS", "0")
    monkeypatch.setenv("CHAT_BUDGET_MAX_EVIDENCE", "-5")
    assert RunBudget.from_env() == RunBudget()

    monkeypatch.setenv("CHAT_BUDGET_MAX_SECONDS", "12.5")
    monkeypatch.setenv("CHAT_BUDGET_MAX_OUTPUT_TOKENS", "300")
    monkeypatch.setenv("CHAT_BUDGET_MAX_EVIDENCE", "4")
    assert RunBudget.from_env() == RunBudget(12.5, 300, 4)
