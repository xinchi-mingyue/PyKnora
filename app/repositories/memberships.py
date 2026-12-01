"""成员关系与身份的数据访问（成员一）。

只做 SQL，不做业务判断——"这个人能不能做这个操作"由 `app/auth/policy.py` 决定。
"""

from __future__ import annotations

from psycopg import Connection

from app.repositories.common import as_uuid


def get_role(conn: Connection, user_id: str, workspace_id: str) -> str | None:
    """查 `memberships.role`；不是该工作区成员（或 ID 非法）返回 None。

    非成员返回 None 是**有意**的：调用方据此区分"不在可访问范围"（404）与
    "是成员但角色不够"（403）——契约 A2 的三档语义靠这个区别。

    ID 非法（不是合法 UUID）同样返回 None：用户可控的路径参数不能让数据库
    抛 `invalid input syntax for type uuid`（那会变成 500）。
    """
    user = as_uuid(user_id)
    workspace = as_uuid(workspace_id)
    if user is None or workspace is None:
        return None

    with conn.cursor() as cur:
        cur.execute(
            "SELECT role FROM memberships WHERE user_id = %s AND workspace_id = %s",
            (user, workspace),
        )
        row = cur.fetchone()
    return row[0] if row else None


def list_workspaces(conn: Connection, user_id: str) -> list[tuple[str, str, str]]:
    """该用户参与的工作区：`[(workspace_id, name, role)]`。"""
    user = as_uuid(user_id)
    if user is None:
        return []

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT w.id, w.name, m.role
              FROM memberships m
              JOIN workspaces w ON w.id = m.workspace_id
             WHERE m.user_id = %s
             ORDER BY w.name
            """,
            (user,),
        )
        rows = cur.fetchall()
    return [(str(row[0]), row[1], row[2]) for row in rows]
