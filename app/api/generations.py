"""索引代次接口（契约 D1 扩展：构建 / 激活 / 回滚）。

为什么单独成文件：
三条路径都跨 `/workspaces/{wid}/knowledge-bases/{kid}/generations` 前缀，
与知识库、文档接口分开，便于评审时看清"这是代次管理，不是 2A 的 CRUD"。

权限：统一用 `index:activate`（契约 A4 第 6 个动作），admin 才有。
归属：`kid` 必须属于 URL 里的 `wid`，查库确认，不信任路径参数。
"""

from uuid import UUID

from fastapi import APIRouter, Depends, status
from psycopg import Connection
from pydantic import BaseModel

from app.auth.identity import Principal, get_principal
from app.auth.policy import require
from app.db import get_db
from app.services import generation_admin
from app.services import knowledge_bases as kb_service

router = APIRouter(prefix="", tags=["generations"])


class BuildGeneration(BaseModel):
    reason: str = ""


@router.post(
    "/workspaces/{wid}/knowledge-bases/{kid}/generations",
    status_code=status.HTTP_201_CREATED,
    summary="构建新索引代次（契约 D1 扩展）",
)
async def build_generation(
    wid: UUID,
    kid: UUID,
    body: BuildGeneration | None = None,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    kb = kb_service.get_in_workspace(conn, str(wid), str(kid))
    await require(principal, kb.workspace_id, "index:activate")
    return generation_admin.build(conn, kb)


@router.post(
    "/workspaces/{wid}/knowledge-bases/{kid}/generations/{gen_id}/activate",
    summary="校验并激活代次（契约 D1 扩展）",
)
async def activate_generation(
    wid: UUID,
    kid: UUID,
    gen_id: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    kb = kb_service.get_in_workspace(conn, str(wid), str(kid))
    await require(principal, kb.workspace_id, "index:activate")
    return generation_admin.activate(conn, kb, str(gen_id))


@router.post(
    "/workspaces/{wid}/knowledge-bases/{kid}/generations/rollback",
    summary="回滚到上一代（契约 D1 扩展）",
)
async def rollback_generation(
    wid: UUID,
    kid: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    kb = kb_service.get_in_workspace(conn, str(wid), str(kid))
    await require(principal, kb.workspace_id, "index:activate")
    return generation_admin.rollback(conn, kb)
