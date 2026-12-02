"""来源与文档版本的数据访问（成员二）。

注意删除顺序（契约 §2 B4）：解 current_version_id → 删 chunks → 删 versions → 删 documents。
"""

# TODO(成员二)：
#   create_source(conn, ...) -> Source
#   create_version(conn, document_id, source_id, content_sha256, parse_status) -> DocumentVersion
#       version_no 由当前最大值 +1 得到
#   get_current_version(conn, document_id) -> DocumentVersion | None
#   find_version_by_hash(conn, document_id, content_sha256) -> DocumentVersion | None   去重用
#   list_versions(conn, document_id) -> list[DocumentVersion]
#   set_current_version(conn, document_id, version_id) -> None
#   update_parse_status(conn, version_id, status) -> None
#   delete_document_cascade(conn, document_id) -> None      按四步顺序，一个事务内
