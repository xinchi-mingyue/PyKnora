"""验证 Python 能连上 Day2 数据库，并确认表结构与迁移都到位。

判定标准三条：
1. 能连接（打印 PostgreSQL 版本）
2. 9 张表齐全
3. 002 的 `document_versions.failure_reason` 存在

CI 里没有 `.env`（只有 `DATABASE_URL` 环境变量），所以先读环境变量、再回退 `.env`。
"""

import os
from pathlib import Path

import psycopg

# 连接串优先级：环境变量 > 项目根目录 .env（本地开发用）
dsn = os.environ.get("DATABASE_URL")

if not dsn:
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("DATABASE_URL="):
                dsn = line.split("=", 1)[1].strip()
                break

if not dsn:
    raise SystemExit("未找到 DATABASE_URL：请设置环境变量，或在项目根目录建 .env")

EXPECTED_TABLES = {
    "workspaces",
    "users",
    "memberships",
    "knowledge_bases",
    "documents",
    "sources",
    "document_versions",
    "index_generations",
    "indexed_chunks",
}

with psycopg.connect(dsn) as conn:
    with conn.cursor() as cur:
        cur.execute("SELECT version();")
        print("连接成功：", cur.fetchone()[0].split(",")[0])

        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' ORDER BY table_name;"
        )
        tables = [r[0] for r in cur.fetchall()]
        print(f"表数量：{len(tables)}")
        for t in tables:
            print("  -", t)

        missing = EXPECTED_TABLES - set(tables)
        if missing:
            raise SystemExit(f"缺少表：{sorted(missing)}")
        print("全部 9 张表齐全。")

        # 002 迁移：document_versions.failure_reason（2B 回传失败原因必须有落点）
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='document_versions';"
        )
        columns = {r[0] for r in cur.fetchall()}
        if "failure_reason" not in columns:
            raise SystemExit(
                "缺少 document_versions.failure_reason："
                "请执行 migrations/002_add_failure_reason.sql"
            )
        print("002 迁移已应用（failure_reason 存在），数据库可用。")
