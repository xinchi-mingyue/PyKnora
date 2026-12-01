"""索引代次与片段的数据访问（成员三）。

检索侧的读取（成员四）也走这里，避免两处各写一份 SQL。
"""

# TODO(成员三)：
#   create_generation(conn, kb_id, generation_no, config_fingerprint, status) -> IndexGeneration
#   next_generation_no(conn, kb_id) -> int
#   set_generation_status(conn, generation_id, status) -> None
#   set_active_generation(conn, kb_id, generation_id) -> None      事务内原子更新
#   get_active_generation(conn, kb_id) -> IndexGeneration | None
#   insert_chunks(conn, generation_id, version_id, chunks) -> int

# TODO(成员四 —— 检索读取)：
#   search_chunks(conn, generation_id, document_ids, query, top_k) -> list[IndexedChunk]
#   get_chunk(conn, chunk_id) -> IndexedChunk | None                引用二次鉴权后读原文
