"""验证 Python 能连上数据库，并确认 Day02+Day03 共 13 张表与 pg_trgm 都就绪。"""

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
    }
    missing = expected - set(tables)
    if missing:
        raise SystemExit(f"缺少表：{missing}（请按编号顺序执行 migrations/*.sql）")

    # 004 迁移依赖的 pg_trgm 扩展（缺了 fusion/trgm 检索会报 similarity 不存在）
    cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'")
    if cur.fetchone() is None:
        raise SystemExit("缺少 pg_trgm 扩展（请执行 migrations/004_day03_trgm.sql）")
    print(f"全部 {len(expected)} 张表与 pg_trgm 扩展齐全，数据库可用。")
