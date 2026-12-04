"""引用原文读取（2A，成员二；读取端点的版本/哈希复核由成员四 M4-3 接入）。

契约 D1 #9 的服务侧。议题一取 C：模块三判一次，这里再判一次——
所以本函数不信任调用方已经鉴权，自己检查"文档是否已删、是否仍是当前版本、
归属哪个工作区"。

`cid` = `indexed_chunks.id`（契约议题五），没有 citations 表。

读取口径（与 06 §5.4 一致）：

| 情况 | 结果 |
|---|---|
| 片段不存在 / 文档已逻辑删除 | 404 |
| 片段所属版本已不是文档当前版本 | 404 |
| 该片段被引用过，且落库版本/`quote_hash` 与当前正文不一致 | 404 |
| 该片段从未被引用（没有 `message_citations` 记录） | 只做"当前版本 + 权限"校验后放行 |
"""

import hashlib
import json

from psycopg import Connection

from app import errors
from app.repositories import chat as chat_repo
from app.repositories import indexing as indexing_repo


def _parse_position(raw: str):
    """source_position 存的是 JSON 字符串；能解析就返回对象，否则原样返回。"""
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def get_citation_content(conn: Connection, chunk_id: str) -> dict:
    """返回正文与归属信息；调用方用 workspace_id 做第二次 require。

    拒绝口径：片段不存在、文档已逻辑删除、版本已过期，一律 404，
    且响应里不含正文/标题/文件名。
    """
    row = indexing_repo.get_chunk_context(conn, chunk_id)
    if row is None or row["deleted_at"] is not None:
        raise errors.not_found("引用不存在")

    # M4-3：活动版本指针变了，旧引用不能打开（硬门槛 3）
    current = indexing_repo.get_current_version_id(conn, row["document_id"])
    if current != row["version_id"]:
        raise errors.not_found("引用不存在")

    return {
        "chunk_id": row["chunk_id"],
        "document_id": row["document_id"],
        "document_version_id": row["version_id"],
        "content": row["content"],
        "source_position": _parse_position(row["source_position"]),
        "document_name": row["document_name"],
        # 仅供路由做第二次鉴权，返回给客户端前会移除
        "workspace_id": row["workspace_id"],
    }


def verify_quote_hash(
    conn: Connection,
    chunk_id: str,
    document_version_id: str,
    content: str,
) -> None:
    """复核落库引用是否仍与当前正文一致。

    - 片段被引用过：落库的 `document_version_id` 必须一致，且
      `quote_hash == sha256(当前正文)`，否则 404（防替换/防旧版）。
    - 片段从未被引用：没有可比对的哈希，只保留调用方已做的
      "版本 + 权限"校验，不额外放行任何受限内容。
    """
    stored = chat_repo.get_latest_citation_by_chunk(conn, chunk_id)
    if stored is None:
        return
    if stored["document_version_id"] != document_version_id:
        raise errors.not_found("引用不存在")
    expected = hashlib.sha256(content.encode("utf-8")).hexdigest()
    if stored["quote_hash"] != expected:
        raise errors.not_found("引用不存在")
