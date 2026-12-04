"""共享库防呆：测试只允许跑在隔离库上（契约 C3 / Day04 规则）。

为什么需要它：
    2026-12-04 有一次，一条命令中途失败导致"切换到隔离库"的环境变量没有设上，
    pytest 于是读了 `.env` 里的 `DATABASE_URL`——那是所有人共用的 `pyknora`——
    8 条用例在共享库上写下了 16 个账号、8 个工作区，跑完才被发现。

规则：
    目标数据库名**恰好等于** `pyknora` 时拒绝运行。隔离库叫 `pyknora_test`、
    `pyknora_gwz`、`pyknora_day04demo` 等，都不等于它，不受影响。

例外：
    CI 的数据库就叫 `pyknora`（.github/workflows/ci.yml），在 GitHub Actions 里放行。
    只有 CI 设置了 `GITHUB_ACTIONS=true`，本机不会命中。
"""

from __future__ import annotations

import os
from urllib.parse import parse_qs, urlsplit

SHARED_DB_NAME = "pyknora"

REFUSAL_MESSAGE = f"""
[db_guard] 拒绝运行：目标是共享库 `{SHARED_DB_NAME}`，测试只能跑在隔离库上。

共享库是所有人共用的，测试会往里写账号、工作区、文档，别人会看到。

改用你自己的隔离库，例如（PowerShell）：
    $env:DATABASE_URL = "postgresql://postgres:密码@localhost:5433/pyknora_test"

提示：把这一步单独执行、确认生效后再跑 pytest，不要和其他命令用 && 串在一起。
"""


def database_name(dsn: str) -> str:
    """从连接串里取数据库名；取不到返回空串。

    支持 `postgresql://user:pw@host:5433/dbname?sslmode=disable`
    与 libpq 关键字格式 `host=localhost dbname=pyknora`。
    """
    text = (dsn or "").strip()
    if not text:
        return ""
    if "://" in text:
        path = urlsplit(text).path.rstrip("/")
        name = path.rsplit("/", 1)[-1] if "/" in path else ""
        if name:
            return name
        query = parse_qs(urlsplit(text).query)
        return (query.get("dbname") or [""])[0]
    for part in text.split():
        key, sep, value = part.partition("=")
        if sep and key.strip().lower() == "dbname":
            return value.strip().strip("'\"")
    return ""


def refusal_reason(dsn: str, *, is_ci: bool | None = None) -> str | None:
    """返回拒绝原因；允许运行时返回 None。"""
    if is_ci is None:
        is_ci = os.environ.get("GITHUB_ACTIONS") == "true"
    if is_ci:
        return None
    if database_name(dsn) == SHARED_DB_NAME:
        return f"目标是共享库 `{SHARED_DB_NAME}`"
    return None


def assert_not_shared_db(dsn: str) -> None:
    """目标是共享库时抛 RuntimeError（在 conftest 导入阶段调用，pytest 会直接中止）。"""
    reason = refusal_reason(dsn)
    if reason is not None:
        raise RuntimeError(reason + REFUSAL_MESSAGE)
