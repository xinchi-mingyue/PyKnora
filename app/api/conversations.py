"""Day03 会话与消息接口。

权限顺序：
    认证 → 查会话归属（仅创建者可读写）→ 对每个绑定 KB 查真实 workspace_id
    → require(kb:read) → 业务

不把受限片段交给模型：检索只发生在会话绑定的 KB 集合内，且每个 KB 都重新判权。
"""

from uuid import UUID

from fastapi import APIRouter, Depends, status
from psycopg import Connection
from pydantic import BaseModel, Field

from app import errors
from app.auth.identity import Principal, get_principal
from app.auth.policy import require
from app.db import get_db
from app.repositories import chat as chat_repo
from app.repositories import indexing
from app.services import chat as chat_service
from app.services import knowledge_bases as kb_service

router = APIRouter(prefix="", tags=["conversations"])


class ConversationCreate(BaseModel):
    kb_ids: list[UUID] = Field(default_factory=list)
    title: str = ""


class MessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=4000)


@router.post(
    "/workspaces/{wid}/conversations",
    status_code=status.HTTP_201_CREATED,
    summary="创建会话（绑定可访问的知识库）",
)
async def create_conversation(
    wid: UUID,
    body: ConversationCreate,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    await require(principal, str(wid), "kb:read")

    kb_ids = [str(kid) for kid in body.kb_ids]
    if not kb_ids:
        kb_ids = [kb.id for kb in kb_service.list_for_workspace(conn, str(wid))]

    for kid in kb_ids:
        scope = indexing.get_searchable_scope(conn, kid)
        if (
            scope is None
            or scope["kb_deleted_at"] is not None
            or scope["workspace_id"] != str(wid)
        ):
            raise errors.not_found("知识库不存在")
        await require(principal, scope["workspace_id"], "kb:read")

    return chat_repo.create_conversation(
        conn, str(wid), principal.user_id, kb_ids, body.title
    )


@router.post(
    "/conversations/{cid}/messages",
    summary="提问（同步 JSON；SSE 延后 Day4）",
)
async def create_message(
    cid: UUID,
    body: MessageCreate,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    conversation = chat_repo.get_conversation(conn, str(cid))
    if conversation is None or conversation["user_id"] != principal.user_id:
        raise errors.not_found("会话不存在")
    if conversation["closed_at"] is not None:
        raise errors.conflict("会话已关闭")

    for kid in conversation["kb_ids"]:
        scope = indexing.get_searchable_scope(conn, kid)
        if scope is None or scope["kb_deleted_at"] is not None:
            raise errors.not_found("知识库不存在")
        await require(principal, scope["workspace_id"], "kb:read")

    return chat_service.answer(conn, principal, conversation, body.content)


@router.get(
    "/conversations/{cid}/messages",
    summary="列出会话消息",
)
async def list_messages(
    cid: UUID,
    limit: int = 50,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    conversation = chat_repo.get_conversation(conn, str(cid))
    if conversation is None or conversation["user_id"] != principal.user_id:
        raise errors.not_found("会话不存在")

    items = chat_repo.list_messages(conn, str(cid), max(1, min(limit, 200)))
    for item in items:
        if item["role"] == "assistant":
            item["citations"] = chat_repo.get_citations(conn, item["id"])
    return {"items": items}
