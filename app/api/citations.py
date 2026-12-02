"""引用接口（契约 D1 第 9 条，成员四 + 成员二）。

关键约束（讲义 7.4 / 数据流图 Q5 / 信任边界④）：
  - 不能因为回答里有 chunk_id 就放行。
  - 文档已逻辑删除、或成员已被撤权时，旧链接必须拒绝（AUTH-09 / AUTH-10）。
  - 议题一已定：引用二次鉴权两处都判（模块三此处判一次，成员二取原文时再判一次）。
"""

from fastapi import APIRouter, Depends, HTTPException
from psycopg import Connection

from app.auth.identity import Principal, get_principal
from app.auth.policy import require
from app.db import get_db
from app.repositories import indexing

router = APIRouter(prefix="/citations", tags=["citations"])


@router.get("/{cid}")
async def open_citation(
    cid: str,
    principal: Principal = Depends(get_principal),  # noqa: B008
    conn: Connection = Depends(get_db),  # noqa: B008
) -> dict:
    # 1. 按 cid 连表取回片段 + 文档归属 + 工作区 + 删除标记（cid = indexed_chunks.id）
    ctx = indexing.get_citation(conn, cid)
    if ctx is None:
        raise HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": "引用不存在"},
        )

    # 2. 文档已逻辑删除 → 旧引用必须拒绝（AUTH-10），与权限无关
    if ctx["document_deleted_at"] is not None:
        raise HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": "引用不存在"},
        )

    # 3. 二次鉴权：取原文前重新 require 一次（议题一：两处都判）
    await require(principal, ctx["workspace_id"], "document:read")

    # 4. 返回原文片段 + 来源位置（契约 D3）
    return {
        "chunk_id": ctx["chunk_id"],
        "document_id": ctx["document_id"],
        "content": ctx["content"],
        "source_position": ctx["source_position"],
        "document_name": ctx["document_name"],
    }
