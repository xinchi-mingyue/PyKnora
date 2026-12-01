"""运行时配置（成员一）。

只做两件事：

1. 读取项目根目录的 `.env`，**只补环境变量里没有的键**（真正的环境变量优先）。
2. 统一给出 `DATABASE_URL`。

没有默认值——连错库比直接报错危险得多。
不引入 python-dotenv：这个需求手写十几行就够，避免为今天的需求多加一个依赖。

> **为什么不让 `app/db.py` 也用这里**：那个文件是成员五维护的，成员一不改他人文件。
> 后续组内若想消除重复，改 `app/db.py` 一行即可（`os.environ.get(...)` → `resolve_dsn()`）。
"""

from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV_PATH = ROOT / ".env"


def load_env_file(path: Path | None = None) -> None:
    """把 .env 里的键值补进 os.environ（已存在的键不覆盖）。"""
    env_path = ENV_PATH if path is None else path
    if not env_path.exists():
        return

    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def resolve_dsn() -> str:
    """数据库连接串。"""
    load_env_file()
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError(
            "未设置 DATABASE_URL。请在项目根目录建 .env（参考 .env.example），"
            "内容形如 DATABASE_URL=postgresql://postgres:密码@localhost:5433/pyknora"
        )
    return dsn
