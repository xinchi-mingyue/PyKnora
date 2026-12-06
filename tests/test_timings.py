"""Day05 可观测性：TTFT / 生成耗时 / 总耗时。

为什么值得单独测：
- 这三个数不是"写进去就行"——它们的关系必须自洽（ttft + generation <= total），
  否则拿去做 P50/P95 的时候会得出"生成比总耗时还长"这种没法解释的结论；
- 六个终态分支里，漏掉任何一个都会让统计缺一块，而缺块不会报错、只会让平均值
  悄悄偏乐观。这里把"有输出就有 ttft、有终态就有 total"钉成断言。
"""

import logging
import time

import psycopg
import pytest

from app.auth.identity import Principal
from app.services import chat as chat_service
from tests.conftest import _dsn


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


def test_completed_run_reports_three_timings(client, tokens, ids):
    """正常回答：三个键都在，且满足 0 <= ttft <= total、generation <= total。"""
    conversation = _create(client, tokens, ids)
    response = _ask(client, tokens, conversation["id"], "住宿报销上限")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "completed", body

    usage = body["usage"]
    for key in ("ttft_ms", "generation_ms", "total_ms"):
        assert key in usage, f"缺 {key}：{usage}"
        assert isinstance(usage[key], int) and usage[key] >= 0, usage

    assert usage["ttft_ms"] <= usage["total_ms"], usage
    assert usage["generation_ms"] <= usage["total_ms"], usage
    # 三段的关系式：total 至少覆盖 ttft + generation，差额是校验与落库的开销
    assert usage["total_ms"] >= usage["ttft_ms"] + usage["generation_ms"], usage


def test_abstained_run_still_has_ttft(client, tokens, ids):
    """拒答也有 TTFT（固定文案就是首段输出），但没有"生成"，故无 generation_ms。

    不做这个断言的话，最容易的写法是"只在生成成功时记 ttft"，结果所有拒答题
    在统计里都没有数据——而拒答恰恰是延迟最需要解释的一类。
    """
    conversation = _create(client, tokens, ids)
    response = _ask(client, tokens, conversation["id"], "公司提供免费月球旅行吗？")

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["status"] == "abstained", body

    usage = body["usage"]
    assert "ttft_ms" in usage, usage
    assert "total_ms" in usage, usage
    assert "generation_ms" not in usage, f"没生成却记了生成耗时：{usage}"
    assert usage["ttft_ms"] <= usage["total_ms"], usage


def test_timings_are_persisted_not_only_returned(client, tokens, ids):
    """耗时必须进 agent_runs.usage：只看响应体等于只有在线可看，事后复盘全丢。"""
    conversation = _create(client, tokens, ids)
    response = _ask(client, tokens, conversation["id"], "住宿报销上限")
    run_id = response.json()["run_id"]

    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute("SELECT usage FROM agent_runs WHERE id = %s", (run_id,))
        row = cur.fetchone()

    assert row is not None, "运行记录没落库"
    usage = row[0]
    assert usage["total_ms"] >= 0
    assert "ttft_ms" in usage


def test_started_at_shifts_the_clock_backwards(client, tokens, ids):
    """传入 80ms 前的 started_at，total_ms 必须把这段也算进去。

    这条区分了两种实现：从函数内部开始计时（看不到前面那段），
    与从 HTTP 请求进入计时（中间件传下来的值）。只有后者才是用户感受的等待。
    """
    conversation = _create(client, tokens, ids)

    with psycopg.connect(_dsn()) as conn:
        events = list(
            chat_service.stream_events(
                conn,
                conversation_id=conversation["id"],
                content="住宿报销上限",
                principal=Principal(user_id=ids["user_a"]),
                started_at=time.perf_counter() - 0.08,
            )
        )

    usage = _terminal_usage(events)
    assert usage["total_ms"] >= 80, f"起点没有被采纳：{usage}"


def test_unusable_started_at_falls_back_to_now(client, tokens, ids):
    """远古/未来的 perf_counter 视为不可比，退回当前时刻而不是算出荒谬值。

    perf_counter 各进程起点不同，跨进程传进来的数可能相差几个数量级；
    不做这道闸，一次错误的传参就能把整张耗时统计表污染成六位数。
    """
    conversation = _create(client, tokens, ids)

    with psycopg.connect(_dsn()) as conn:
        events = list(
            chat_service.stream_events(
                conn,
                conversation_id=conversation["id"],
                content="住宿报销上限",
                principal=Principal(user_id=ids["user_a"]),
                started_at=0.0,
            )
        )

    usage = _terminal_usage(events)
    assert 0 <= usage["total_ms"] < 60_000, f"起点未被拦下：{usage}"


def test_retrieval_failure_has_total_but_no_ttft(client, tokens, ids, monkeypatch):
    """检索就失败：没有产出任何文字，所以不该有 ttft；但终态仍要有总耗时。

    这里查库而不是读 `run_failed` 事件：该事件只带 error 与 message_id，
    不带 usage。而"事后复盘"本来就只能读库，用哪个来源写测试就该跟哪个来源一致。
    """

    def _boom(*args, **kwargs):
        raise RuntimeError("模拟检索故障")

    monkeypatch.setattr(chat_service, "_retrieve", _boom)
    conversation = _create(client, tokens, ids)

    with psycopg.connect(_dsn()) as conn:
        events = list(
            chat_service.stream_events(
                conn,
                conversation_id=conversation["id"],
                content="住宿报销上限",
                principal=Principal(user_id=ids["user_a"]),
            )
        )

    run_id = next(e.data["run_id"] for e in events if e.type == "run_started")
    usage = _stored_usage(run_id)
    assert "ttft_ms" not in usage, usage
    assert "total_ms" in usage, usage


def test_access_log_marks_streaming_requests(client, tokens, ids, caplog):
    """SSE 请求在访问日志里必须标 stream=True。

    守的是一个真踩到的坑：`BaseHTTPMiddleware` 的 `call_next` 返回的是内部包装类，
    `isinstance(response, StreamingResponse)` 判不出来，日志会把流式请求记成普通
    请求——于是 elapsed_ms 看着"很快"，而客户端其实还在收数据，读日志的人会误判。
    """
    conversation = _create(client, tokens, ids)

    with caplog.at_level(logging.INFO, logger="app.main"):
        response = client.post(
            f"/conversations/{conversation['id']}/messages",
            headers={**_auth(tokens), "Accept": "text/event-stream"},
            json={"content": "住宿报销上限", "stream": True},
        )
        response.read()  # 把 SSE 读完，确保生成器真的迭代过

    lines = [r.getMessage() for r in caplog.records if r.name == "app.main"]
    assert any("stream=True" in line for line in lines), lines


# ------------------------------------------------------------------ 小工具


def _stored_usage(run_id: str) -> dict:
    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute("SELECT usage FROM agent_runs WHERE id = %s", (run_id,))
        row = cur.fetchone()
    assert row is not None, f"运行记录没落库：{run_id}"
    return row[0]


def _terminal_usage(events) -> dict:
    terminal = [e for e in events if e.type in ("run_completed", "run_failed")]
    assert terminal, f"没有终态事件：{[e.type for e in events]}"
    return terminal[-1].data.get("usage") or {}
