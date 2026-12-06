"""Day03/Day04 会话与消息接口。

权限顺序（不变）：
    认证 → 查会话归属（仅创建者可读写）→ 对每个绑定 KB 查真实 workspace_id
    → require(kb:read) → 业务

Day03 遗留 SAFE-07：列历史消息也走上面第 3、4 步（`_ensure_kbs_readable`），
与发新问题同一处实现——撤权后旧回答不再可读。

Day04 新增（契约 B1）：
    同一端点两种模式 —— `stream=true` 且 `Accept` 含 `text/event-stream` 时返回 SSE，
    其他情况返回 Day03 的同步 JSON。两种模式消费**同一个**事件生成器。
"""

import json
from uuid import UUID

from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import StreamingResponse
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

# SSE 响应头（契约 B1）：禁用缓存与反向代理缓冲
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


class ConversationCreate(BaseModel):
    kb_ids: list[UUID] = Field(default_factory=list)
    title: str = ""


class MessageCreate(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    #: 省略或 false 时行为与 Day03 完全一致（契约 B1）
    stream: bool = False


def _wants_stream(request: Request, body: MessageCreate) -> bool:
    """两个条件同时满足才走 SSE：请求体 stream=true 且 Accept 含 text/event-stream。"""
    accept = request.headers.get("accept") or ""
    return bool(body.stream) and "text/event-stream" in accept.lower()


async def _ensure_kbs_readable(
    conn: Connection, principal: Principal, conversation: dict
) -> None:
    """会话绑定的每个知识库，当前用户现在都得有 `kb:read`；否则 404（SAFE-07）。

    为什么每次都要复查：会话是"当时有权"时建的，权限之后可能被收回。
    只校验"这个会话是不是你的"不够——被移出工作区的人仍然是会话的主人，
    不复查的话，他还能读到当初基于那个工作区资料生成的回答。

    列历史消息与发新问题共用这一处：两个入口漏掉任何一个，另一个都形同虚设。
    知识库已删除也按 404，与"无权读取"同码（契约 A2，防存在性探测）。
    """
    for kid in conversation["kb_ids"]:
        scope = indexing.get_searchable_scope(conn, kid)
        if scope is None or scope["kb_deleted_at"] is not None:
            raise errors.not_found("知识库不存在")
        await require(principal, scope["workspace_id"], "kb:read")


def _sse(event: chat_service.RunEvent, sequence: int) -> str:
    """线上格式（契约 B2）：id 递增、单行 JSON、空行结束。"""
    payload = json.dumps(event.data, ensure_ascii=False)
    return f"id: {sequence}\nevent: {event.type}\ndata: {payload}\n\n"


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
    summary="提问（stream=true 返回 SSE，否则同步 JSON）",
)
async def create_message(
    cid: UUID,
    body: MessageCreate,
    request: Request,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
):
    conversation = chat_repo.get_conversation(conn, str(cid))
    if conversation is None or conversation["user_id"] != principal.user_id:
        raise errors.not_found("会话不存在")
    if conversation["closed_at"] is not None:
        raise errors.conflict("会话已关闭")

    await _ensure_kbs_readable(conn, principal, conversation)

    # 计时起点与追踪 ID 都取自中间件放进 request.state 的值：TTFT 要从请求
    # 进入算起（含鉴权、依赖解析、查会话），request_id 要让 SSE 生成器也带上。
    started_at = getattr(request.state, "request_started_at", None)
    request_id = getattr(request.state, "request_id", None)

    if _wants_stream(request, body):

        def event_stream():
            events = chat_service.stream_events(
                conn,
                conversation_id=str(cid),
                content=body.content,
                principal=principal,
                started_at=started_at,
                request_id=request_id,
            )
            for sequence, event in enumerate(events, start=1):
                yield _sse(event, sequence)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers=_SSE_HEADERS,
        )

    return chat_service.answer(
        conn,
        principal,
        conversation,
        body.content,
        started_at=started_at,
        request_id=request_id,
    )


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
    await _ensure_kbs_readable(conn, principal, conversation)

    items = chat_repo.list_messages(conn, str(cid), max(1, min(limit, 200)))
    cited_versions: set[str] = set()
    for item in items:
        # 所有消息都带 withdrawn，形状统一；用户自己的提问永远是 False
        item["withdrawn"] = False
        if item["role"] == "assistant":
            item["citations"] = chat_repo.get_citations(conn, item["id"])
            cited_versions.update(c["document_version_id"] for c in item["citations"])
    _withdraw_answers_of_deleted_documents(conn, items, cited_versions)
    return {"items": items}


def _withdraw_answers_of_deleted_documents(
    conn: Connection, items: list[dict], cited_versions: set[str]
) -> None:
    """回答引用的证据里有一份文档已被删除 → 这条回答对所有人不再展示原文。

    这是"删除"的第三个落点：检索搜不到、引用链接打不开之后，补上"回答正文本身"。
    只改读取，不改库：库里的原文不动，`GET …/messages` 把正文换成固定提示、
    引用清空、`withdrawn=true`。

    边界（有意收窄）：
    - 只针对**文档已删除**。给文档追加新版本不算——否则成员每次更新文档，
      自己的历史对话都会消失；
    - 一条回答引用多段证据、其中一段的文档被删，整条回答隐藏：正文混在一起，
      无法只去掉一部分；
    - 只影响列历史消息。新提问在生成前就会校验引用，不会产出引用已删文档的回答。
    """
    deleted = chat_repo.find_deleted_versions(conn, sorted(cited_versions))
    if not deleted:
        return
    for item in items:
        if item["role"] != "assistant":
            continue
        if any(c["document_version_id"] in deleted for c in item["citations"]):
            item["content"] = chat_service.WITHDRAWN_MESSAGE
            item["citations"] = []
            item["withdrawn"] = True
