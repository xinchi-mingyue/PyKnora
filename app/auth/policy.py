"""统一鉴权入口（契约 A3 / A4）。

角色只存在 `memberships.role` 一个地方（契约 A3），本模块是**唯一**读取它并做判定的地方，
其他模块不要另写一份角色表——漏一个入口就是一个漏洞。

固定调用顺序（契约 A4）：

    认证 → 查库取出 resource_workspace_id（不信任 URL 里的 wid）→ 查 memberships → 校验 action

**resource_workspace_id 必须是从库里查出来的归属**，不能是 URL 里的 `wid`。

响应语义（契约 A2）：

| 情形 | 状态码 | code |
|---|---|---|
| 没有凭据 / 令牌无效 / 过期 | 401 | `unauthenticated` |
| 身份有效，但无权执行该操作 | 403 | `forbidden` |
| 身份有效，但资源不在当前用户的可访问范围内 | 404 | `not_found` |

为什么无权**读取**统一返 404：避免用状态码探测"这个知识库/文档是否存在"（契约 A2、Day1 C11）。
**写操作**被拒统一返 403——操作类型本身合法，只是角色不够（契约 A2 的括号说明）。
"""

from __future__ import annotations

import logging
import os
from typing import Final

import psycopg
from fastapi import HTTPException
from psycopg import Connection
from starlette.concurrency import run_in_threadpool

import app.config  # noqa: F401  # 导入即加载 .env，把 DATABASE_URL 补进 os.environ
from app.auth.identity import Principal
from app.repositories.memberships import get_role

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------- 动作词表
#
# **原本这 6 个**，来源为讲义 §7.3 示例，契约 A4.1 已签字（v0.3）；
# 第 7 个 `member:manage` 由 Day02 遗留 N1 的契约补充记录在案。
# 契约原文："不得自行发明新名字"，需要新增时走契约修订（全组同意 + 留痕）。
#
#   kb:read         查看知识库、检索           （D1 第 2、8 条）
#   kb:write        创建 / 修改知识库           （D1 第 1、3 条）
#   kb:delete       删除知识库                 （D1 第 4 条）
#   document:read   查看文档与版本、打开引用   （D1 第 6、7、9 条）
#   document:write  导入 / 删除文档            （D1 第 5、10 条）
#   index:activate  激活 / 回滚索引代次
#   member:manage   查看 / 邀请 / 调整 / 移出工作区成员（Day02 遗留 N1 补充，仅 admin）

READ_ACTIONS: Final[frozenset[str]] = frozenset({"kb:read", "document:read"})

WRITE_ACTIONS: Final[frozenset[str]] = frozenset(
    {"kb:write", "kb:delete", "document:write", "index:activate", "member:manage"}
)

# 契约 A3（= 讲义 §7.2 课堂角色与权限矩阵）。
# 讲义矩阵只列了 8 个动作；这里按契约 A4.1 的 6 个动作名归位。
ROLE_PERMISSIONS: Final[dict[str, frozenset[str]]] = {
    "admin": frozenset(
        {
            "kb:read",
            "kb:write",
            "kb:delete",
            "document:read",
            "document:write",
            "index:activate",
            "member:manage",
        }
    ),
    "contributor": frozenset(
        {"kb:read", "kb:write", "document:read", "document:write"}
    ),
    "reader": frozenset({"kb:read", "document:read"}),
}


def is_write_action(action: str) -> bool:
    """写操作（含会改变状态或授权关系的动作）。"""
    return action in WRITE_ACTIONS


def permissions_of(role: str | None) -> frozenset[str]:
    """某个角色允许的动作集合。未知角色一律空集合（默认拒绝）。"""
    return ROLE_PERMISSIONS.get(role or "", frozenset())


# ---------------------------------------------------------------- 错误语义


def _not_found() -> HTTPException:
    """404：资源不在可访问范围内。**message 里不能出现任何资源信息**。"""
    return HTTPException(
        status_code=404,
        detail={"code": "not_found", "message": "资源不存在"},
    )


def _forbidden() -> HTTPException:
    """403：身份有效，但角色不够。"""
    return HTTPException(
        status_code=403,
        detail={"code": "forbidden", "message": "当前角色无权执行该操作"},
    )


# ---------------------------------------------------------------- 核心判定


async def require(
    principal: Principal,
    resource_workspace_id: str,
    action: str,
) -> None:
    """统一鉴权入口：无权时抛 403（写）或 404（读）。

    **签名与契约 C2 逐字一致**（principal → resource_workspace_id → action，三个参数）。
    组长要求"成员一换真鉴权时签名不能变，否则二三四要改代码"——所以这里不加任何可选参数。

    路由里已经有连接、想省一次开连接，用 `require_in(conn, principal, ws, action)`，
    判定逻辑与本函数完全一致。
    """
    role = await _role_without_conn(principal.user_id, resource_workspace_id)
    _ensure_allowed(role, action, principal, resource_workspace_id)


async def require_in(
    conn: Connection,
    principal: Principal,
    resource_workspace_id: str,
    action: str,
) -> None:
    """`require()` 的"已有连接"版本：判定逻辑完全一致，只是省一次开连接。"""
    role = get_role(conn, principal.user_id, resource_workspace_id)
    _ensure_allowed(role, action, principal, resource_workspace_id)


def _ensure_allowed(
    role: str | None,
    action: str,
    principal: Principal,
    resource_workspace_id: str,
) -> None:
    """角色判定 + 拒绝时的日志与异常。`require` 与 `require_in` 共用。

    分档规则（契约 A2）：

    - **不是该工作区成员**：读 → 404（与"资源不存在"同码，防存在性探测）；写 → 403
    - **是成员但角色不够**：403（操作类型本身合法，只是角色不够）
    """
    if role is None:
        logger.info(
            "拒绝访问：user=%s ws=%s action=%s —— 不是该工作区成员",
            principal.user_id,
            resource_workspace_id,
            action,
        )
        raise _not_found() if not is_write_action(action) else _forbidden()

    if action not in permissions_of(role):
        logger.info(
            "拒绝访问：user=%s ws=%s action=%s role=%s —— 角色不够",
            principal.user_id,
            resource_workspace_id,
            action,
            role,
        )
        raise _forbidden()


async def _role_without_conn(user_id: str, workspace_id: str) -> str | None:
    """没有现成连接时，自行开一条查 memberships。

    数据库查询是同步的，放线程池里跑，别阻塞事件循环。
    """

    def _query() -> str | None:
        dsn = os.environ.get("DATABASE_URL")
        if not dsn:
            raise RuntimeError(
                "未设置 DATABASE_URL。请在项目根目录建 .env（参考 .env.example），"
                "内容形如 DATABASE_URL=postgresql://postgres:密码@localhost:5433/pyknora"
            )
        with psycopg.connect(dsn) as conn:
            return get_role(conn, user_id, workspace_id)

    return await run_in_threadpool(_query)
