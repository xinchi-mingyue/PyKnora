"""引用接口（契约 D1 第 9 条，成员四 + 成员二）。

契约 C1 的目录清单里没有列出本文件，但 D1 第 9 条要求 GET /citations/{cid}，
且 AUTH-08/09/10 都依赖它，所以单独成文件。

分工：路由先按议题一取 C 判一次（成员四的活），
2A 的 `get_citation_content` 内部再判一次（文档已删 → 404），两处都判。
`cid` = `indexed_chunks.id`（契约议题五）。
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
    payload = citation_service.get_citation_content(conn, str(cid))
    # 第一处鉴权：用片段所属的真实工作区，不用 URL 参数
    await require(principal, payload["workspace_id"], "document:read")
    payload.pop("workspace_id")
    return payload
