"""账号与成员关系的数据访问（Day02 遗留 N1）。

只做 SQL，不做业务判断——"这个人能不能进这个工作区"仍由 `app/auth/policy.py` 决定，
"最后一个 admin 能不能走"由 `app/api/workspaces.py` 判。
"""

from __future__ import annotations

from psycopg import Connection
from psycopg.rows import dict_row

from app.repositories.common import as_uuid

ROLE_ADMIN = "admin"

_USER_COLUMNS = "id, email, display_name, external_subject, password_hash"


def _public(row: dict) -> dict:
    """对外形状：绝不能带 password_hash。"""
    return {
        "user_id": str(row["id"]),
        "email": row["email"],
        "display_name": row["display_name"] or row["email"] or "",
    }


def get_user_by_email(conn: Connection, email: str) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT {_USER_COLUMNS} FROM users WHERE lower(email) = lower(%s)",
            (email,),
        )
        row = cur.fetchone()
    return dict(row) if row else None


def get_user(conn: Connection, user_id: str) -> dict | None:
    user = as_uuid(user_id)
    if user is None:
        return None
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(f"SELECT {_USER_COLUMNS} FROM users WHERE id = %s", (user,))
        row = cur.fetchone()
    return dict(row) if row else None


def create_user(
    conn: Connection, *, email: str, password_hash: str | None, display_name: str | None
) -> dict:
    """建账号。`external_subject` 写 `local:<email>`：沿用 001 的 UNIQUE 约束，不加新约束。"""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            INSERT INTO users (email, password_hash, display_name, external_subject)
            VALUES (%s, %s, %s, %s)
            RETURNING id, email, display_name, external_subject, password_hash
            """,
            (email, password_hash, display_name, f"local:{email.lower()}"),
        )
        row = cur.fetchone()
        assert row is not None  # INSERT … RETURNING 必有一行
        return dict(row)


# ---------------------------------------------------------------- 工作区


def get_workspace(conn: Connection, workspace_id: str) -> dict | None:
    wid = as_uuid(workspace_id)
    if wid is None:
        return None
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT id, name FROM workspaces WHERE id = %s", (wid,))
        row = cur.fetchone()
    return {"workspace_id": str(row["id"]), "name": row["name"]} if row else None


def create_workspace(conn: Connection, *, name: str, owner_id: str) -> dict:
    """建工作区，并把创建者写成 admin。两步在调用方的事务里，要么都成要么都不成。"""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            "INSERT INTO workspaces (name) VALUES (%s) RETURNING id, name", (name,)
        )
        workspace_row = cur.fetchone()
        assert workspace_row is not None  # INSERT … RETURNING 必有一行
        workspace = dict(workspace_row)
        cur.execute(
            "INSERT INTO memberships (user_id, workspace_id, role) VALUES (%s, %s, %s)",
            (as_uuid(owner_id), workspace["id"], ROLE_ADMIN),
        )
    return {"workspace_id": str(workspace["id"]), "name": workspace["name"]}


# ---------------------------------------------------------------- 成员


def list_members(conn: Connection, workspace_id: str) -> list[dict]:
    """成员列表（不含口令摘要）：按 admin → contributor → reader 再按邮箱排序。"""
    wid = as_uuid(workspace_id)
    if wid is None:
        return []
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT u.id, u.email, u.display_name, u.external_subject, m.role
              FROM memberships m
              JOIN users u ON u.id = m.user_id
             WHERE m.workspace_id = %s
             ORDER BY array_position(ARRAY['admin','contributor','reader'], m.role),
                      lower(coalesce(u.email, u.external_subject))
            """,
            (wid,),
        )
        rows = cur.fetchall()
    return [
        {
            "user_id": str(row["id"]),
            "email": row["email"],
            "display_name": row["display_name"] or row["email"] or "",
            "role": row["role"],
        }
        for row in rows
    ]


def count_admins(
    conn: Connection, workspace_id: str, *, exclude_user: str | None = None
) -> int:
    wid = as_uuid(workspace_id)
    if wid is None:
        return 0
    sql = "SELECT count(*) FROM memberships WHERE workspace_id = %s AND role = %s"
    params: list = [wid, ROLE_ADMIN]
    if exclude_user is not None:
        sql += " AND user_id <> %s"
        params.append(as_uuid(exclude_user))
    with conn.cursor() as cur:
        cur.execute(sql, params)
        row = cur.fetchone()
        return int(row[0]) if row else 0


def add_member(conn: Connection, *, workspace_id: str, user_id: str, role: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO memberships (user_id, workspace_id, role)
            VALUES (%s, %s, %s)
            ON CONFLICT (user_id, workspace_id) DO UPDATE SET role = EXCLUDED.role
            """,
            (as_uuid(user_id), as_uuid(workspace_id), role),
        )


def set_member_role(
    conn: Connection, *, workspace_id: str, user_id: str, role: str | None
) -> bool:
    """改角色；`role=None` 表示移出工作区。返回是否真的改到了行。"""
    with conn.cursor() as cur:
        if role is None:
            cur.execute(
                "DELETE FROM memberships WHERE user_id = %s AND workspace_id = %s",
                (as_uuid(user_id), as_uuid(workspace_id)),
            )
        else:
            cur.execute(
                "UPDATE memberships SET role = %s WHERE user_id = %s AND workspace_id = %s",
                (role, as_uuid(user_id), as_uuid(workspace_id)),
            )
        return cur.rowcount > 0


def list_workspaces_of(conn: Connection, user_id: str) -> list[dict]:
    user = as_uuid(user_id)
    if user is None:
        return []
    with conn.cursor(row_factory=dict_row) as cur:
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
    return [
        {"workspace_id": str(row["id"]), "name": row["name"], "role": row["role"]}
        for row in rows
    ]


__all__ = [
    "add_member",
    "count_admins",
    "create_user",
    "create_workspace",
    "get_user",
    "get_user_by_email",
    "get_workspace",
    "list_members",
    "list_workspaces_of",
    "set_member_role",
]
