"""引用原文读取（2A，成员二）。

契约 D1 #9 的服务侧。议题一取 C：模块三判一次，这里再判一次——
所以本函数不信任调用方已经鉴权，自己检查“文档是否已删、归属哪个工作区”。

`cid` = `indexed_chunks.id`（契约议题五），没有 citations 表。
"""

import json

from psycopg import Connection

from app import errors
from app.repositories import indexing as indexing_repo


def _parse_position(raw: str):
    """source_position 存的是 JSON 字符串；能解析就返回对象，否则原样返回。"""
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def get_citation_content(conn: Connection, chunk_id: str) -> dict:
    """返回正文与归属信息；调用方用 workspace_id 做第二次 require。

    拒绝口径：片段不存在、文档已逻辑删除，一律 404，且响应里不含正文/标题/文件名。
    """
    row = indexing_repo.get_chunk_context(conn, chunk_id)
    if row is None or row["deleted_at"] is not None:
        raise errors.not_found("引用不存在")

    return {
        "chunk_id": row["chunk_id"],
        "document_id": row["document_id"],
        "content": row["content"],
        "source_position": _parse_position(row["source_position"]),
        "document_name": row["document_name"],
        # 仅供路由做第二次鉴权，返回给客户端前会移除
        "workspace_id": row["workspace_id"],
    }
