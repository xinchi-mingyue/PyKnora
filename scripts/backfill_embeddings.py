"""回填片段向量（Day02 遗留 N4）。

给 indexed_chunks.embedding 为空的片段补向量。两种场景都用它：
- 迁移 008 之前入库的存量片段；
- 入库时 ollama 没开，片段写进去了但没算向量。

用法（连哪个库由 DATABASE_URL 决定，不传就读项目根目录的 .env）：
    # 先看有多少条要补，不写库
    uv run python scripts/backfill_embeddings.py --dry-run

    # 回填全部
    uv run python scripts/backfill_embeddings.py

    # 只回填某个知识库（按它的当前代次）
    uv run python scripts/backfill_embeddings.py --kb-id <uuid>

可重复执行：只挑 embedding IS NULL 的行，跑第二遍是 0 行。
只写 indexed_chunks.embedding 一列，不动片段内容、不动代次、不动状态。

模型维度必须与列定义一致（vector(768)）。换模型 = 换维度，
那时要先清空本列再整体重算，不能新旧向量混在一张表里做余弦比较。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import psycopg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app.config  # noqa: F401  # 导入即加载 .env

SELECT_SQL = """
    SELECT ic.id::text, ic.content
      FROM indexed_chunks ic
     WHERE ic.embedding IS NULL
       AND (%(kb_id)s::uuid IS NULL OR ic.generation_id IN (
               SELECT id FROM index_generations WHERE kb_id = %(kb_id)s::uuid
           ))
     ORDER BY ic.id
     LIMIT %(batch)s
"""
UPDATE_SQL = "UPDATE indexed_chunks SET embedding = %s::vector WHERE id = %s::uuid"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--kb-id", default=None, help="只回填这个知识库的片段")
    parser.add_argument(
        "--batch", type=int, default=32, help="每批多少条（也是每次 HTTP 请求的条数）"
    )
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写库")
    args = parser.parse_args()

    from app.services import embedding

    if not embedding.is_enabled():
        print(
            'EMBEDDING_ENABLED 不是 1：先在环境里打开再跑（例如 $env:EMBEDDING_ENABLED = "1"）'
        )
        return 2

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        print("未设置 DATABASE_URL")
        return 2

    # 自己拼 WHERE 计数，不复用上面那条带 LIMIT 的查询
    kb_filter = (
        " AND generation_id IN (SELECT id FROM index_generations WHERE kb_id = %s::uuid)"
        if args.kb_id
        else ""
    )
    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*), count(embedding) FROM indexed_chunks WHERE true"
            + kb_filter,
            (args.kb_id,) if args.kb_id else (),
        )
        total, already = cur.fetchone()
    print(f"片段共 {total} 条，已有向量 {already} 条，待回填 {total - already} 条")
    print(
        f"模型：{embedding.model_name()} @ {os.environ.get('EMBEDDING_URL', embedding.DEFAULT_URL)}"
    )
    if args.dry_run:
        return 0

    done = failed = 0
    started = time.perf_counter()
    with psycopg.connect(dsn) as conn:
        seen: set[str] = set()
        while True:
            with conn.cursor() as cur:
                cur.execute(SELECT_SQL, {"kb_id": args.kb_id, "batch": args.batch})
                rows = cur.fetchall()
            if not rows:
                break
            # 防死循环：本批全部失败时行不会变，下一轮还会取到同样的行
            if all(row[0] in seen for row in rows):
                print("本批全部失败且无进展，停止。")
                break
            seen.update(row[0] for row in rows)

            vectors = embedding.embed_texts([row[1] for row in rows])
            if vectors is None:
                failed += len(rows)
                print(
                    f"  这一批 {len(rows)} 条向量化失败，跳过（稍后重跑本脚本即可补上）"
                )
                continue
            with conn.cursor() as cur:
                cur.executemany(
                    UPDATE_SQL,
                    [
                        (json.dumps(vector), row[0])
                        for row, vector in zip(rows, vectors, strict=True)
                    ],
                )
            conn.commit()
            done += len(rows)
            print(f"  已回填 {done} 条" + (f"，失败 {failed} 条" if failed else ""))

    elapsed = time.perf_counter() - started
    print(f"完成：回填 {done} 条，失败 {failed} 条，用时 {elapsed:.1f}s")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
