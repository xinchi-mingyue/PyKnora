"""知识库与文档的数据访问（成员二）。

只做 SQL，不做权限判断（权限由 `require()` 前置完成）。
"""

# TODO(成员二)：
#   create_kb(conn, workspace_id, name, description) -> KnowledgeBase
#   list_kbs(conn, workspace_id) -> list[KnowledgeBase]          过滤 deleted_at IS NULL
#   get_kb(conn, kb_id) -> KnowledgeBase | None
#   update_kb(conn, kb_id, name, description) -> KnowledgeBase
#   soft_delete_kb(conn, kb_id) -> None
#   create_document(conn, workspace_id, kb_id, logical_name) -> Document
#   list_documents(conn, kb_id) -> list[Document]
