"""引用接口（契约 D1 第 9 条，成员四 + 成员二）。

契约 C1 的目录清单里没有列出本文件，但 D1 第 9 条要求 GET /citations/{cid}，
且 AUTH-08/09/10 都依赖它，所以单独成文件。

关键约束（讲义 7.4 / 数据流图 Q5 / 信任边界④）：
  - 不能因为回答里有 chunk_id 就放行。
  - 文档已逻辑删除、或成员已被撤权时，旧链接必须拒绝（AUTH-09 / AUTH-10）。

分工（议题一已定：两处都判）：
  - 路由在这里 require 一次（用片段归属的真实工作区，不用 URL 参数）；
  - 2A 的 `get_citation_content` 取原文时再判一次
    （片段不存在 / 文档已逻辑删除 → 404，且响应不带出正文）。

`cid` = `indexed_chunks.id`（契约议题五），不建 citations 表。
"""

from uuid import UUID

from fastapi import APIRouter, Depends
from psycopg import Connection

from app.auth.identity import Principal, get_principal
from app.auth.policy import require
from app.db import get_db
from app.services import citations as citation_service

router = APIRouter(prefix="/citations", tags=["citations"])


@router.get("/{cid}", summary="打开引用（契约 D1 #9，二次鉴权）")
async def get_citation(
    cid: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    # 取原文（服务层判一次：片段不存在 / 文档已逻辑删除 → 404，不带出正文）
    payload = citation_service.get_citation_content(conn, str(cid))
    # 第二处鉴权：用片段所属的真实工作区，不用 URL 参数
    await require(principal, payload["workspace_id"], "document:read")
    payload.pop("workspace_id")
    return payload
