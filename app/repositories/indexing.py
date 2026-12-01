"""索引代次与片段的数据访问（成员三）。

检索侧的读取（成员四）也走这里，避免两处各写一份 SQL。

本文件目前只落地了两个被 2A 依赖的函数（B4 的 ② 与引用原文读取），
其余索引构建/切换仍留给成员三。
"""

from psycopg import Connection
from psycopg.rows import dict_row

# TODO(成员三)：
#   create_generation(conn, kb_id, generation_no, config_fingerprint, status) -> IndexGeneration
#   next_generation_no(conn, kb_id) -> int
#   set_generation_status(conn, generation_id, status) -> None
#   set_active_generation(conn, kb_id, generation_id) -> None      事务内原子更新
#   get_active_generation(conn, kb_id) -> IndexGeneration | None
#   insert_chunks(conn, generation_id, version_id, chunks) -> int

# TODO(成员四 —— 检索读取)：
#   search_chunks(conn, generation_id, document_ids, query, top_k) -> list[IndexedChunk]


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
