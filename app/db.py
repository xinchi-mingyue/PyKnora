"""数据库连接（契约 C2）。

get_db() 是 FastAPI 依赖：每个请求开一个连接，请求结束关闭。
连接串只从环境变量 DATABASE_URL 读取，不设默认值——避免连错库却毫无提示。
"""

import os
from collections.abc import Iterator

import psycopg
from psycopg import Connection

import app.config  # noqa: F401  # 导入即加载 .env，把缺失的键补进 os.environ


def get_db() -> Iterator[Connection]:
    """按请求提供数据库连接。

    读不到 DATABASE_URL 时直接抛 RuntimeError，不做静默回退。
    """
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError(
            "未设置环境变量 DATABASE_URL。请先 cp .env.example .env，"
            "并确认其中 DATABASE_URL=postgresql://postgres:...@localhost:5433/pyknora"
        )

    conn = psycopg.connect(dsn)
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
