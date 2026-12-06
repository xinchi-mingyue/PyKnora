"""Day05 可观测性：request_id 进日志，而不只在响应头里。

这些测试守的是一件很具体的事：出问题时，客户端报回来的那个 ID，能不能在
服务端日志里被 grep 到。所以断言都落在"格式化后的那一行"上，而不是
"变量被设置过"——后者可以成立而日志照样没有它。
"""

import json
import logging

from app.logging_setup import (
    JsonFormatter,
    KeyValueFormatter,
    configure_logging,
    request_id_var,
)


def _record(message: str = "hello", *args) -> logging.LogRecord:
    return logging.LogRecord(
        name="app.services.chat",
        level=logging.INFO,
        pathname="chat.py",
        lineno=1,
        msg=message,
        args=args,
        exc_info=None,
    )


def test_kv_formatter_prints_request_id():
    token = request_id_var.set("req_abcdefgh")
    try:
        line = KeyValueFormatter().format(_record("run status=%s", "completed"))
    finally:
        request_id_var.reset(token)

    assert "rid=req_abcdefgh" in line
    assert "run status=completed" in line


def test_json_formatter_is_one_valid_json_object():
    token = request_id_var.set("req_abcdefgh")
    try:
        line = JsonFormatter().format(_record("run status=%s", "completed"))
    finally:
        request_id_var.reset(token)

    payload = json.loads(line)  # 单行、可解析，采集侧才拆得开
    assert payload["request_id"] == "req_abcdefgh"
    assert payload["logger"] == "app.services.chat"
    assert payload["message"] == "run status=completed"


def test_kv_formatter_keeps_message_on_one_line():
    """消息里带换行时不能把日志拆成两条 —— 按行采集会把它读成两条不相干的记录。"""
    line = KeyValueFormatter().format(_record("第一行\n第二行"))
    assert "\n" not in line
    assert "第一行\\n第二行" in line


def test_missing_request_id_is_shown_as_dash():
    """启动期日志不属于任何请求：显示 `rid=-`，一眼能区分，而不是留空。"""
    assert request_id_var.get() == "-"
    assert "rid=-" in KeyValueFormatter().format(_record())


def test_configure_logging_is_idempotent():
    """重复调用不该叠加 handler —— 叠一次日志就出现两遍，排查时先怀疑人生。"""
    configure_logging()
    before = len(logging.getLogger().handlers)
    configure_logging()
    configure_logging()
    assert len(logging.getLogger().handlers) == before


def test_middleware_binds_request_id_for_log_records(client):
    """走一次真实请求，在 app.main 输出日志的那一刻读 contextvar。

    这是"响应头里的 ID" 与 "日志里的 ID" 之间的那座桥：只测 formatter
    无法证明中间件真的把它设进上下文，只测响应头也无法证明日志拿得到。
    """
    seen: list[str] = []

    class _Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(request_id_var.get())

    handler = _Grab()
    logger = logging.getLogger("app.main")
    logger.addHandler(handler)
    try:
        response = client.get("/health", headers={"X-Request-ID": "req_abcdefgh"})
    finally:
        logger.removeHandler(handler)

    assert response.headers["X-Request-ID"] == "req_abcdefgh"
    assert "req_abcdefgh" in seen
