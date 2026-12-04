"""工作区与成员管理接口（Day02 遗留 N1，FR-001）。

Day02 时这里是占位：契约 D1 没有"纯工作区"路径，一个人要进工作区只能直接改
`memberships` 表。本文件补上四件事：
- `GET   /workspaces`                     我参与的工作区（登录后选哪个）
- `POST  /workspaces`                     新建工作区，创建者即 admin
- `GET   /workspaces/{wid}/members`       成员列表
- `POST / PATCH / DELETE …/members/{uid}` 邀请 / 改角色 / 移出

鉴权口径不变（契约 A2 / A4）：先查库确认工作区存在（不存在 → 404），
再用**库里查出来的** workspace_id 走 `require_in(..., "member:manage")`：
非成员 → 403（写操作），角色不够 → 403。`member:manage` 只有 admin 有。

最后一条 admin 不可降级、不可移出，否则这个工作区从此没人能管理人——返回 409。
"""

from __future__ import annotations

from uuid import UUID

from fastapi import APIRouter, Depends, Response, status
from psycopg import Connection
from pydantic import BaseModel, Field

from app import errors
from app.auth.identity import Principal, get_principal
from app.auth.policy import require_in
from app.db import get_db
from app.repositories import users as users_repo

router = APIRouter(prefix="/workspaces", tags=["workspaces"])

ROLES = ("admin", "contributor", "reader")


class WorkspaceCreate(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class MemberAdd(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    role: str = "reader"


class MemberUpdate(BaseModel):
    role: str


def _check_role(role: str) -> None:
    if role not in ROLES:
        raise errors.invalid_input(f"role 只能是 {' / '.join(ROLES)}")


def _member_dict(row: dict) -> dict:
    return {
        "user_id": row["user_id"],
        "email": row["email"],
        "display_name": row["display_name"],
        "role": row["role"],
    }


def _load_workspace(conn: Connection, wid: UUID) -> str:
    """工作区不存在 → 404。返回字符串形式的 ID，后面一律用它，不再信任路径参数。"""
    workspace = users_repo.get_workspace(conn, str(wid))
    if workspace is None:
        raise errors.not_found("工作区不存在")
    return workspace["workspace_id"]


@router.get("", summary="我参与的工作区")
async def list_my_workspaces(
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> list[dict]:
    return users_repo.list_workspaces_of(conn, principal.user_id)


@router.post(
    "", status_code=status.HTTP_201_CREATED, summary="新建工作区（创建者为 admin）"
)
def create_workspace(
    body: WorkspaceCreate,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    created = users_repo.create_workspace(
        conn, name=body.name.strip(), owner_id=principal.user_id
    )
    return {**created, "role": "admin"}


@router.get("/{wid}/members", summary="成员列表（仅 admin）")
async def list_members(
    wid: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> list[dict]:
    workspace_id = _load_workspace(conn, wid)
    await require_in(conn, principal, workspace_id, "member:manage")
    return [_member_dict(row) for row in users_repo.list_members(conn, workspace_id)]


@router.post(
    "/{wid}/members",
    status_code=status.HTTP_201_CREATED,
    summary="邀请成员（仅 admin）",
)
async def add_member(
    wid: UUID,
    body: MemberAdd,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    _check_role(body.role)
    workspace_id = _load_workspace(conn, wid)
    await require_in(conn, principal, workspace_id, "member:manage")

    user = users_repo.get_user_by_email(conn, body.email.strip())
    if user is None:
        # 调用方是 admin，不存在就直说，不按"防枚举"藏起来
        raise errors.not_found("该邮箱尚未注册")
    if str(user["id"]) == principal.user_id and body.role != "admin":
        raise errors.conflict("不能降低自己的角色")

    users_repo.add_member(
        conn, workspace_id=workspace_id, user_id=str(user["id"]), role=body.role
    )
    return {
        "workspace_id": workspace_id,
        "user_id": str(user["id"]),
        "email": user["email"],
        "display_name": user["display_name"] or user["email"] or "",
        "role": body.role,
    }


@router.patch("/{wid}/members/{uid}", summary="修改成员角色（仅 admin）")
async def update_member(
    wid: UUID,
    uid: UUID,
    body: MemberUpdate,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    _check_role(body.role)
    workspace_id = _load_workspace(conn, wid)
    await require_in(conn, principal, workspace_id, "member:manage")

    target = str(uid)
    if target == principal.user_id and body.role != "admin":
        raise errors.conflict("不能降低自己的角色")
    # 最后一个 admin 不能降级：之后没人能再管理人员，只能改库恢复
    if (
        body.role != "admin"
        and users_repo.count_admins(conn, workspace_id, exclude_user=target) == 0
    ):
        raise errors.conflict("工作区至少需要保留一名 admin")

    if not users_repo.set_member_role(
        conn, workspace_id=workspace_id, user_id=target, role=body.role
    ):
        raise errors.not_found("该用户不是工作区成员")
    return {"workspace_id": workspace_id, "user_id": target, "role": body.role}


@router.delete(
    "/{wid}/members/{uid}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="移出成员（仅 admin）",
)
async def remove_member(
    wid: UUID,
    uid: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> Response:
    workspace_id = _load_workspace(conn, wid)
    await require_in(conn, principal, workspace_id, "member:manage")

    target = str(uid)
    if users_repo.count_admins(conn, workspace_id, exclude_user=target) == 0:
        # 自己就是唯一的 admin（或目标不存在但自己是唯一 admin）：都不能让工作区失去管理人
        raise errors.conflict("工作区至少需要保留一名 admin")

    if not users_repo.set_member_role(
        conn, workspace_id=workspace_id, user_id=target, role=None
    ):
        raise errors.not_found("该用户不是工作区成员")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
