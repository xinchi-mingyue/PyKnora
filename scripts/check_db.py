"""验证 Python 能连上数据库，并确认 Day02–Day04 共 14 张表、pg_trgm 与 007/008 新增列都就绪。"""

import os
from pathlib import Path

import psycopg

# 读取 DATABASE_URL：优先环境变量，其次 .env（不引入额外依赖，手动解析）。
# 与 app/config.py 同一规则——只补充、不覆盖，方便用隔离库校验：
#   DATABASE_URL=postgresql://... uv run python scripts/check_db.py
dsn = os.environ.get("DATABASE_URL")
env_path = Path(__file__).resolve().parent.parent / ".env"
if env_path.exists():
    for line in env_path.read_text(encoding="utf-8").splitlines():
        if dsn is None and line.startswith("DATABASE_URL="):
            dsn = line.split("=", 1)[1].strip()
            break

if not dsn:
    raise SystemExit("未找到 DATABASE_URL，请设置环境变量或检查 .env 文件")

with psycopg.connect(dsn) as conn, conn.cursor() as cur:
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
        # Day02（001/002 迁移）
        "workspaces",
        "users",
        "memberships",
        "knowledge_bases",
        "documents",
        "sources",
        "document_versions",
        "index_generations",
        "indexed_chunks",
        # Day03（003 迁移：会话/消息/引用/运行记录）
        "conversations",
        "messages",
        "message_citations",
        "agent_runs",
        # Day04（005 迁移：Celery 异步入库任务）
        "ingestion_jobs",
    }
    missing = expected - set(tables)
    if missing:
        raise SystemExit(f"缺少表：{missing}（请按编号顺序执行 migrations/*.sql）")

    # 004 迁移依赖的 pg_trgm 扩展（缺了 fusion/trgm 检索会报 similarity 不存在）
    cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
    if cur.fetchone() is None:
        raise SystemExit("缺少 pg_trgm 扩展（请执行 migrations/004_day03_trgm.sql）")

    # 007 / 008 不新建表，只加列：按列名校验，否则漏执行了也报"齐全"
    cur.execute(
        "SELECT table_name, column_name FROM information_schema.columns"
        " WHERE table_schema='public' AND (table_name, column_name) IN"
        " (('users','email'), ('users','password_hash'), ('indexed_chunks','embedding'))"
    )
    columns = {(r[0], r[1]) for r in cur.fetchall()}
    if ("users", "email") not in columns or ("users", "password_hash") not in columns:
        raise SystemExit(
            "缺少 users.email / password_hash（请执行 migrations/007_auth_members.sql）"
        )
    if ("indexed_chunks", "embedding") not in columns:
        raise SystemExit(
            "缺少 indexed_chunks.embedding（请执行 migrations/008_chunk_embeddings.sql）"
        )
    print(
        f"全部 {len(expected)} 张表、pg_trgm / vector 扩展与 007/008 的列齐全，数据库可用。"
    )
