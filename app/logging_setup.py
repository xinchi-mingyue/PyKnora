"""结构化日志 + request_id 贯穿（Day05 可观测性）。

背景
----
本项目原先**没有任何 logging 配置**：5 个模块调了 `getLogger`，却没有 handler、
没有 formatter，实际靠 root 的默认行为（只输出 WARNING 及以上、裸文本）。
`request_id` 只存在于响应头和错误体里——线上出问题，客户端报一个 ID，
服务端日志里找不到对应那行，这条线断在中间。

这里补三件东西，仍然不引第三方依赖（与 `app/config.py` 同一取向）：

1. `request_id_var`：ContextVar。中间件 set 一次，任意深度的 logger 都能取到，
   不必层层传参；SSE 这种响应返回后仍在跑的生成器，由 service 层显式再 set 一次。
2. 两个 Formatter：`kv` 给人看也能 grep，`json` 给采集用。两者都把 request_id
   拼进每一行，格式固定，不会因为消息里带换行而把一条日志拆成多行。
3. `configure_logging()`：幂等，且**只在 root 还没有 handler 时**才安装。
   uvicorn 与 pytest 各有自己的日志配置，抢过来会把他们原有的输出搞坏。

环境变量
--------
- `LOG_LEVEL`  默认 INFO（DEBUG/INFO/WARNING/ERROR/CRITICAL）
- `LOG_FORMAT` 默认 kv，可选 json
"""

from __future__ import annotations

import json
import logging
import os
import sys
from contextvars import ContextVar

#: 当前请求的追踪 ID。默认 "-" 而不是空串：日志里 `rid=-` 一眼能看出「这不属于
#: 任何请求」，比如启动期日志；而空值会看起来像字段没写出来。
request_id_var: ContextVar[str] = ContextVar("request_id", default="-")

_CONFIGURED = False


def _one_line(text: str) -> str:
    """把消息压成一行：多行 traceback 之外的内容换行会断开日志行。"""
    return text.replace("\r", "\\r").replace("\n", "\\n")


class KeyValueFormatter(logging.Formatter):
    """`时间 级别 logger rid=xxx 消息`，既能人读也便于 grep `rid=`。"""

    def format(self, record: logging.LogRecord) -> str:
        line = (
            f"{self.formatTime(record, '%Y-%m-%dT%H:%M:%S')} "
            f"{record.levelname:<8} {record.name} "
            f"rid={request_id_var.get()} {_one_line(record.getMessage())}"
        )
        if record.exc_info:
            # 异常堆栈保持多行：压成一行会让人读不出调用链
            line = f"{line}\n{self.formatException(record.exc_info)}"
        return line


class JsonFormatter(logging.Formatter):
    """每行一个 JSON 对象，供日志采集使用。"""

    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": self.formatTime(record, "%Y-%m-%dT%H:%M:%S"),
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id_var.get(),
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging() -> None:
    """安装 handler 与格式；重复调用只生效一次。

    `root.handlers` 非空时**不改**：说明有人已经配过（uvicorn 的 dictConfig、
    pytest 的 caplog、或宿主平台的采集器）。我们的 formatter 能装就装，
    装不上也不该覆盖别人的——覆盖的后果是那些日志突然换个格式，排查时更难读。
    """
    global _CONFIGURED
    if _CONFIGURED:
        return
    _CONFIGURED = True

    level_name = (os.environ.get("LOG_LEVEL") or "INFO").strip().upper()
    level = getattr(logging, level_name, logging.INFO)
    fmt = (os.environ.get("LOG_FORMAT") or "kv").strip().lower()

    root = logging.getLogger()
    if not root.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(JsonFormatter() if fmt == "json" else KeyValueFormatter())
        root.addHandler(handler)
    root.setLevel(level)

    # httpx 的 "HTTP Request: ..." 与我们自己的 http 访问日志是同一件事。
    # root 设成 INFO 后它会跟着刷屏，一次请求两行、其中一行没有业务信息。
    logging.getLogger("httpx").setLevel(logging.WARNING)
