"""成员一 · 授权层单元测试（契约 A3 / A4）。

这一组**不依赖任何人的接口**：直接打 `policy.require()`，
所以成员二/三/四的接口还没写完，它照样能跑、能守住回归。

覆盖三件事：

1. **角色矩阵**（契约 A3 / 讲义 §7.2）——三种角色 × 6 个动作
2. **403 / 404 分档**（契约 A2）——非成员读 404、非成员写 403、成员角色不够 403
3. **权限每次查库**——撤销成员关系后，同一个令牌立刻失效（讲义 §8.2 AUTH-09 的机制）

跑法：

    uv run pytest tests/test_policy_module1.py -v
"""

from __future__ import annotations

import asyncio
import uuid

import psycopg
import pytest
from fastapi import HTTPException

from app.auth.identity import Principal
from app.auth.policy import (
    READ_ACTIONS,
    ROLE_PERMISSIONS,
    WRITE_ACTIONS,
    permissions_of,
    require,
    require_in,
)
from app.repositories.memberships import get_role
from tests.conftest import ID, _dsn


def _status(principal: Principal, workspace_id: str, action: str) -> int:
    """调 `require()`：成功返回 200，被拒返回对应状态码。"""

    async def _run() -> int:
        try:
            await require(principal, workspace_id, action)
        except HTTPException as exc:
            return exc.status_code
        return 200

    return asyncio.run(_run())


@pytest.fixture
def temp_workspace():
    """临时工作区，用完即删——不动共享库里 wa / wb 的固定成员关系。"""
    workspace_id = str(uuid.uuid4())
    with psycopg.connect(_dsn(), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO workspaces (id, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (workspace_id, "临时测试工作区"),
        )
    try:
        yield workspace_id
    finally:
        with psycopg.connect(_dsn(), autocommit=True) as conn:
            conn.execute(
                "DELETE FROM memberships WHERE workspace_id = %s", (workspace_id,)
            )
            conn.execute("DELETE FROM workspaces WHERE id = %s", (workspace_id,))


# ---------------------------------------------------------------- 1. 角色矩阵


def test_action_vocabulary_matches_contract():
    """动作词表就是契约 A4.1 的 6 个 + N1 补充的 1 个，不能多也不能少。

    第 7 个 `member:manage` 是 Day02 遗留 N1（成员管理）新增的，
    变更记录见 docs/Day05/00-Day02遗留补齐契约.md §2；除此之外不许再发明动作名。
    """
    assert READ_ACTIONS | WRITE_ACTIONS == {
        "kb:read",
        "kb:write",
        "kb:delete",
        "document:read",
        "document:write",
        "index:activate",
        "member:manage",
    }
    assert READ_ACTIONS & WRITE_ACTIONS == frozenset()


@pytest.mark.parametrize(
    ("role", "action", "allowed"),
    [
        # admin：全都要
        ("admin", "kb:read", True),
        ("admin", "kb:write", True),
        ("admin", "kb:delete", True),
        ("admin", "document:read", True),
        ("admin", "document:write", True),
        ("admin", "index:activate", True),
        ("admin", "member:manage", True),
        # contributor：能建能写，不能删库、不能切代次、不能管人
        ("contributor", "kb:read", True),
        ("contributor", "kb:write", True),
        ("contributor", "kb:delete", False),
        ("contributor", "document:read", True),
        ("contributor", "document:write", True),
        ("contributor", "index:activate", False),
        ("contributor", "member:manage", False),
        # reader：只读
        ("reader", "kb:read", True),
        ("reader", "kb:write", False),
        ("reader", "kb:delete", False),
        ("reader", "document:read", True),
        ("reader", "document:write", False),
        ("reader", "index:activate", False),
        ("reader", "member:manage", False),
    ],
)
def test_role_matrix(role, action, allowed):
    """契约 A3 的角色矩阵逐格核对（讲义 §7.2）。"""
    assert (action in permissions_of(role)) is allowed


def test_unknown_role_gets_no_permission():
    """未知角色一律没有任何权限（默认拒绝，不能"先放行再说"）。"""
    assert permissions_of("superuser") == frozenset()
    assert permissions_of(None) == frozenset()


def test_matrix_covers_every_action():
    """矩阵里每个动作都要给 admin，否则说明词表和矩阵对不上。"""
    for action in READ_ACTIONS | WRITE_ACTIONS:
        assert action in ROLE_PERMISSIONS["admin"]


# ---------------------------------------------------------------- 2. 403 / 404 分档


def test_admin_can_do_everything(ids):
    """admin 在自己的工作区里，6 个动作全放行。"""
    principal = Principal(user_id=ID["admin_a"])
    for action in READ_ACTIONS | WRITE_ACTIONS:
        assert _status(principal, ids["wa"], action) == 200


def test_contributor_cannot_delete_kb(ids):
    """AUTH-06：contributor 不能删知识库 → 403（角色不够）。"""
    principal = Principal(user_id=ID["user_a"])
    assert _status(principal, ids["wa"], "kb:delete") == 403


def test_reader_cannot_write(ids):
    """AUTH-05：reader 不能上传文档 → 403。"""
    principal = Principal(user_id=ID["user_b"])
    assert _status(principal, ids["wb"], "document:write") == 403
    assert _status(principal, ids["wb"], "kb:write") == 403


def test_reader_can_read(ids):
    """reader 在自己的工作区里，读是放行的。"""
    principal = Principal(user_id=ID["user_b"])
    assert _status(principal, ids["wb"], "kb:read") == 200
    assert _status(principal, ids["wb"], "document:read") == 200


def test_non_member_read_returns_404(ids):
    """非成员**读** → 404（与"资源不存在"同码，防存在性探测）。"""
    principal = Principal(user_id=ID["user_a"])  # A 的成员，不是 B 的
    assert _status(principal, ids["wb"], "kb:read") == 404
    assert _status(principal, ids["wb"], "document:read") == 404


def test_non_member_write_returns_403(ids):
    """非成员**写** → 403（契约 A2 的写操作越权条款）。"""
    principal = Principal(user_id=ID["user_a"])
    assert _status(principal, ids["wb"], "kb:write") == 403
    assert _status(principal, ids["wb"], "document:write") == 403


def test_invalid_id_does_not_crash_the_database(ids):
    """非法 UUID → 按"不存在"处理，**不能**让数据库抛异常变成 500。

    用户可控的路径参数（wid / kid / cid）传进来一个非法 UUID 时，
    psycopg 会抛 `invalid input syntax for type uuid`。
    仓储层必须先校验，把它变成"查不到" → 走 404 那条路。
    """
    principal = Principal(user_id=ID["user_a"])

    assert _status(principal, "not-a-uuid", "kb:read") == 404
    assert _status(principal, "99999999-9999-4999-8999-999999999999", "kb:read") == 404
    # 用户 ID 非法同样不能崩
    bad_principal = Principal(user_id="not-a-uuid")
    assert _status(bad_principal, ids["wa"], "kb:read") == 404


def test_denied_response_body_has_no_resource_info(ids):
    """被拒时的响应体里不能出现任何资源信息（契约 A2 + 讲义 §8.2）。"""
    principal = Principal(user_id=ID["user_a"])

    async def _run():
        try:
            await require(principal, ids["wb"], "kb:read")
        except HTTPException as exc:
            return exc

    exc = asyncio.run(_run())
    assert exc.status_code == 404
    assert exc.detail["code"] == "not_found"
    assert ids["secret_marker"] not in str(exc.detail)
    assert ids["wb"] not in str(exc.detail)
    assert "财务" not in str(exc.detail)


# ---------------------------------------------------------------- 3. 权限每次查库


def test_get_role_reads_memberships(ids):
    """`get_role` 查 memberships：成员返回角色，非成员返回 None。"""
    with psycopg.connect(_dsn()) as conn:
        assert get_role(conn, ID["admin_a"], ids["wa"]) == "admin"
        assert get_role(conn, ID["user_a"], ids["wa"]) == "contributor"
        assert get_role(conn, ID["user_b"], ids["wb"]) == "reader"
        # user_a 不是 B 的成员
        assert get_role(conn, ID["user_a"], ids["wb"]) is None


def test_revoked_membership_takes_effect_immediately(ids, temp_workspace):
    """撤销成员关系后，**同一个令牌**立刻失效。

    权限每次都查库，不缓存在令牌里，所以撤权立即生效，不用等令牌过期
    （讲义 §8.2 AUTH-09 的机制）。
    """
    with psycopg.connect(_dsn(), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO memberships (user_id, workspace_id, role) "
            "VALUES (%s, %s, 'reader') ON CONFLICT (user_id, workspace_id) DO NOTHING",
            (ID["user_b"], temp_workspace),
        )

    principal = Principal(user_id=ID["user_b"])
    assert _status(principal, temp_workspace, "kb:read") == 200

    # 撤权
    with psycopg.connect(_dsn(), autocommit=True) as conn:
        conn.execute(
            "DELETE FROM memberships WHERE user_id = %s AND workspace_id = %s",
            (ID["user_b"], temp_workspace),
        )

    # 同一个身份，立刻失效
    assert _status(principal, temp_workspace, "kb:read") == 404


def test_role_change_takes_effect_immediately(ids, temp_workspace):
    """角色被调整后，下一次判定就用新角色——不缓存。"""
    with psycopg.connect(_dsn(), autocommit=True) as conn:
        conn.execute(
            "INSERT INTO memberships (user_id, workspace_id, role) "
            "VALUES (%s, %s, 'reader') ON CONFLICT (user_id, workspace_id) DO NOTHING",
            (ID["user_a"], temp_workspace),
        )

    principal = Principal(user_id=ID["user_a"])
    assert _status(principal, temp_workspace, "kb:write") == 403

    with psycopg.connect(_dsn(), autocommit=True) as conn:
        conn.execute(
            "UPDATE memberships SET role = 'contributor' "
            "WHERE user_id = %s AND workspace_id = %s",
            (ID["user_a"], temp_workspace),
        )

    assert _status(principal, temp_workspace, "kb:write") == 200


# ---------------------------------------------------------------- 4. 契约签名


def test_require_signature_matches_contract():
    """`require` 的签名与契约 C2 逐字一致——组员按契约调用就行。"""
    import inspect

    params = list(inspect.signature(require).parameters)
    assert params == ["principal", "resource_workspace_id", "action"]


def test_require_in_matches_require(ids):
    """`require_in`（复用连接版）与 `require`（自开连接版）判定一致。"""
    principal = Principal(user_id=ID["user_a"])

    async def _run():
        with psycopg.connect(_dsn()) as conn:
            try:
                await require_in(conn, principal, ids["wa"], "kb:delete")
            except HTTPException as exc:
                return exc.status_code
            return 200

    assert asyncio.run(_run()) == 403
    assert _status(principal, ids["wa"], "kb:delete") == 403
