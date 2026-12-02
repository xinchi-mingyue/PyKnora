"""知识库接口（契约 D1 第 1～4 条，成员二）。

路由只做三件事：解析参数、取可信身份、调 require + service。
不写 SQL、不写 Hash，资源归属与 B4 删除都在 service / repository 里。

注意：`wid` 只是路径参数，不是“已授权”的证明。更新/删除/导入这类操作
必须先按 kid 查出真实 workspace_id，再拿它去 require（契约 A4）。
"""

from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from psycopg import Connection
from pydantic import BaseModel, Field

from app.auth.identity import Principal, get_principal
from app.auth.policy import require
from app.db import get_db
from app.models.entities import KnowledgeBase
from app.services import knowledge_bases as kb_service

router = APIRouter(prefix="/workspaces/{wid}/knowledge-bases", tags=["knowledge-bases"])


class KnowledgeBaseCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = ""


class KnowledgeBaseUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    description: str | None = None


@router.post(
    "", status_code=status.HTTP_201_CREATED, summary="创建知识库（契约 D1 #1）"
)
async def create_knowledge_base(
    wid: UUID,
    body: KnowledgeBaseCreate,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> KnowledgeBase:
    await require(principal, str(wid), "kb:write")
    return kb_service.create(conn, str(wid), body.name, body.description)


@router.get("", summary="列出工作区知识库（契约 D1 #2）")
async def list_knowledge_bases(
    wid: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> list[KnowledgeBase]:
    await require(principal, str(wid), "kb:read")
    return kb_service.list_for_workspace(conn, str(wid))


@router.patch("/{kid}", summary="更新知识库名称/描述（契约 D1 #3）")
async def update_knowledge_base(
    wid: UUID,
    kid: UUID,
    body: KnowledgeBaseUpdate,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> KnowledgeBase:
    kb = kb_service.get_in_workspace(conn, str(wid), str(kid))
    await require(principal, kb.workspace_id, "kb:write")
    return kb_service.update(conn, kb, body.name, body.description)


@router.delete(
    "/{kid}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="逻辑删除知识库（契约 D1 #4）",
)
async def delete_knowledge_base(
    wid: UUID,
    kid: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> Response:
    kb = kb_service.get_in_workspace(conn, str(wid), str(kid))
    await require(principal, kb.workspace_id, "kb:delete")
    kb_service.delete(conn, kb)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
