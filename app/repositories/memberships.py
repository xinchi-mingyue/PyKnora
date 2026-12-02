"""成员关系与身份的数据访问（成员一）。

只做 SQL，不做业务判断——"这个人能不能做这个操作"由 `app/auth/policy.py` 决定。
"""

# TODO(成员一)：
#   get_role(conn, user_id, workspace_id) -> str | None     查 memberships.role
#   list_workspaces(conn, user_id) -> list[str]             该用户可访问的工作区
#   get_user_by_subject(conn, external_subject) -> User | None
