"""索引代次与片段的数据访问（成员三）。

检索侧的读取（成员四）也走这里，避免两处各写一份 SQL。

本文件目前落地的是被 2A 与检索依赖的函数：
  - B4 删除清理钩子、引用原文读取（成员二）
  - 检索范围与关键词检索（成员四）
其余索引构建/切换仍留给成员三。
"""

from collections.abc import Sequence

from psycopg import Connection
from psycopg.rows import dict_row

from app.models.entities import IndexedChunk

# TODO(成员三)：
#   create_generation(conn, kb_id, generation_no, config_fingerprint, status) -> IndexGeneration
#   next_generation_no(conn, kb_id) -> int
#   set_generation_status(conn, generation_id, status) -> None
#   set_active_generation(conn, kb_id, generation_id) -> None      事务内原子更新
#   get_active_generation(conn, kb_id) -> IndexGeneration | None
#   insert_chunks(conn, generation_id, version_id, chunks) -> int


# ---------------------------------------------------------------- 成员二（写入 / 删除侧）


def delete_chunks_by_document(conn: Connection, document_id: str) -> int:
    """契约 B4 第 ② 步：按文档清片段，返回删除行数。

    由 2A 的删除流程调用；只按 document_version 归属删，不碰别的文档。
    """
    cur = conn.execute(
        """
        DELETE FROM indexed_chunks
         WHERE document_version_id IN (
               SELECT id FROM document_versions WHERE document_id = %s::uuid
         )
        """,
        (document_id,),
    )
    return cur.rowcount


def get_chunk_context(conn: Connection, chunk_id: str) -> dict | None:
    """按 cid（= indexed_chunks.id，契约议题五）取原文与归属信息。

    返回的 workspace_id / deleted_at 供 2A 做二次鉴权和“已删拒绝”判断，
    不带标题以外的任何展示字段，拒绝时不会泄露正文。
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT c.id::text            AS chunk_id,
                   c.content,
                   c.source_position,
                   v.id::text            AS version_id,
                   v.document_id::text   AS document_id,
                   d.logical_name        AS document_name,
                   d.workspace_id::text  AS workspace_id,
                   d.deleted_at
              FROM indexed_chunks c
              JOIN document_versions v ON v.id = c.document_version_id
              JOIN documents d         ON d.id = v.document_id
             WHERE c.id = %s::uuid
            """,
            (chunk_id,),
        )
        return cur.fetchone()


# ---------------------------------------------------------------- 成员四（检索读取）
# 这些是检索侧的只读 SQL，不做权限判断——权限由调用方先 require() 完成。
# 约定：UUID 列一律 `::text` 读出/比较，Python 层全程用字符串，
#       避免 psycopg 把 uuid 对象和 text 参数混用导致 "operator does not exist: text = uuid"。


def get_current_version_id(conn: Connection, document_id: str) -> str | None:
    """文档当前活动版本 id；文档不存在返回 None。

    引用复核用它判断「引用的还是不是当前版本」：切换版本后旧引用必须失效
    （讲义 6.5 / 硬门槛 3）。
    """
    sql = """
        SELECT current_version_id::text
        FROM documents
        WHERE id::text = %s
    """
    with conn.cursor() as cur:
        cur.execute(sql, (document_id,))
        row = cur.fetchone()
    return row[0] if row else None


def get_searchable_scope(conn: Connection, kb_id: str) -> dict | None:
    """取知识库的可检索范围：真实 workspace_id、active 代次、是否已删除。"""
    sql = """
        SELECT workspace_id::text, active_generation_id::text, deleted_at
        FROM knowledge_bases
        WHERE id::text = %s
    """
    with conn.cursor() as cur:
        cur.execute(sql, (kb_id,))
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "workspace_id": row[0],
        "active_generation_id": row[1],
        "kb_deleted_at": row[2],
    }


def list_searchable_documents(
    conn: Connection, kb_id: str
) -> list[tuple[str, str, str]]:
    """取该库下未删除、且已有当前版本的文档 (document_id, current_version_id, logical_name)。"""
    sql = """
        SELECT id::text, current_version_id::text, logical_name
        FROM documents
        WHERE kb_id::text = %s
          AND deleted_at IS NULL
          AND current_version_id IS NOT NULL
    """
    with conn.cursor() as cur:
        cur.execute(sql, (kb_id,))
        return cur.fetchall()


def search_chunks(
    conn: Connection,
    generation_id: str,
    document_version_ids: Sequence[str],
    query: str,
    top_k: int,
) -> list[IndexedChunk]:
    """在指定代次 + 授权文档当前版本范围内做关键词检索（今天不接向量检索）。"""
    if not document_version_ids:
        return []
    sql = """
        SELECT id::text, generation_id::text, document_version_id::text,
               chunk_no, content, source_position
        FROM indexed_chunks
        WHERE generation_id::text = %(generation_id)s
          AND document_version_id::text = ANY(%(version_ids)s)
          AND content ILIKE %(pattern)s
        ORDER BY chunk_no
        LIMIT %(top_k)s
    """
    with conn.cursor() as cur:
        cur.execute(
            sql,
            {
                "generation_id": generation_id,
                "version_ids": [str(v) for v in document_version_ids],
                "pattern": f"%{query}%",
                "top_k": top_k,
            },
        )
        rows = cur.fetchall()
    return [IndexedChunk(*row) for row in rows]


def get_citation(conn: Connection, chunk_id: str) -> dict | None:
    """引用二次鉴权：按 cid 连表取回片段 + 文档归属 + 工作区 + 删除标记。

    与 `get_chunk_context` 等价（后者是 2A 服务层在用的版本）；
    保留本函数供检索侧直接调用，两处 SQL 口径保持一致。
    """
    sql = """
        SELECT
            ic.id::text          AS chunk_id,
            ic.content           AS content,
            ic.source_position   AS source_position,
            dv.document_id::text AS document_id,
            d.logical_name       AS document_name,
            d.workspace_id::text AS workspace_id,
            d.deleted_at         AS document_deleted_at
        FROM indexed_chunks ic
        JOIN document_versions dv ON dv.id = ic.document_version_id
        JOIN documents d          ON d.id  = dv.document_id
        WHERE ic.id::text = %s
    """
    with conn.cursor() as cur:
        cur.execute(sql, (chunk_id,))
        row = cur.fetchone()
    if row is None:
        return None
    keys = (
        "chunk_id",
        "content",
        "source_position",
        "document_id",
        "document_name",
        "workspace_id",
        "document_deleted_at",
    )
    return dict(zip(keys, row))


def list_generations(conn, kb_id: str) -> list[dict]:
    """列出某知识库的全部代次，按 generation_no 升序。"""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id::text AS id, generation_no, status
              FROM index_generations
             WHERE kb_id = %s::uuid
             ORDER BY generation_no
            """,
            (kb_id,),
        )
        return cur.fetchall()
