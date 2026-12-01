"""验证 Python 能连上 Day2 数据库，并确认 9 张表都存在。"""
import os
from pathlib import Path

import psycopg

# 从 .env 读取 DATABASE_URL（不引入额外依赖，手动解析）
env_path = Path(__file__).resolve().parent.parent / ".env"
dsn = None
if env_path.exists():
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if line.startswith("DATABASE_URL="):
            dsn = line.split("=", 1)[1].strip()
            break

if not dsn:
    raise SystemExit("未找到 DATABASE_URL，请检查 .env 文件")

with psycopg.connect(dsn) as conn:
    with conn.cursor() as cur:
        cur.execute("SELECT version();")
        version = cur.fetchone()[0]
        print("连接成功：", version.split(",")[0])

        cur.execute(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema='public' ORDER BY table_name;"
        )
        tables = [r[0] for r in cur.fetchall()]
        print(f"表数量：{len(tables)}")
        for t in tables:
            print("  -", t)

        expected = {
            "workspaces", "users", "memberships", "knowledge_bases",
            "documents", "sources", "document_versions",
            "index_generations", "indexed_chunks",
        }
        missing = expected - set(tables)
        if missing:
            raise SystemExit(f"缺少表：{missing}")
        print("全部 9 张表齐全。")

        # 002 迁移：document_versions.failure_reason（2B 回传失败原因必须有落点）
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='public' AND table_name='document_versions';"
        )
        columns = {r[0] for r in cur.fetchall()}
        if "failure_reason" not in columns:
            raise SystemExit(
                "缺少 document_versions.failure_reason：请执行 migrations/002_add_failure_reason.sql"
            )
        print("002 迁移已应用（failure_reason 存在），数据库可用。")
