"""数据库连接（契约 C2）。

get_db() 是 FastAPI 依赖：每个请求开一个连接，正常结束提交，抛异常回滚。
连接串优先读环境变量 DATABASE_URL，其次读项目根目录的 .env（与 conftest、check_db 一致），
两者都没有时直接抛 RuntimeError，不做静默回退——避免连错库却毫无提示。
"""

import os
from collections.abc import Iterator
from pathlib import Path

import psycopg
from psycopg import Connection

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def _dsn() -> str:
    dsn = os.environ.get("DATABASE_URL")
    if not dsn and ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            if line.startswith("DATABASE_URL="):
                dsn = line.split("=", 1)[1].strip()
                break

    if not dsn:
        raise RuntimeError(
            "未设置 DATABASE_URL。请先 cp .env.example .env，"
            "并确认其中 DATABASE_URL=postgresql://postgres:...@localhost:5433/pyknora"
        )
    return dsn


def get_db() -> Iterator[Connection]:
    """按请求提供数据库连接：成功提交，异常回滚，最后关闭。"""
    conn = psycopg.connect(_dsn())
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
