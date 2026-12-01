"""成员一（可信身份与权限）· 令牌层测试。

范围说明：

1. **令牌层测试**（今天已实现，全部通过）
   覆盖契约 A1 v0.3：令牌由服务端签发并签名，服务端验签 + 验有效期后才得出 `Principal`；
   裸 `users.id` 当令牌必须被拒。

2. **接口层越权测试**：在 `tests/test_access_control.py`（成员五维护，AUTH-01～12）
   与 `tests/test_e2e.py`（端到端六步）。本文件**不重复**那两套，只补它们缺的：
   **令牌层的正例测试**——令牌格式、有效期、签名、裸 UUID 被拒这些，
   在接口层用例里只会间接碰到，没有单独守过。

跑法：

    uv run pytest -q
"""

from __future__ import annotations

import asyncio

import pytest
from fastapi import HTTPException
from starlette.routing import Match

from app.auth.identity import Principal, get_principal, issue_token
from app.main import app
from tests.conftest import ID


def _headers(token: str) -> dict[str, str]:
    """令牌 → 请求头。"""
    return {"Authorization": token}


def _route_exists(method: str, path: str) -> bool:
    """这个路径上真的有路由吗？（而不是"路径写错 → 404"）"""
    scope = {
        "type": "http",
        "path": path,
        "method": method,
        "headers": [],
        "root_path": "",
        "app": app,
    }
    return any(route.matches(scope)[0] == Match.FULL for route in app.routes)


def _call(client, method: str, path: str, **kwargs):
    """发请求；**路由还没实现就先 xfail**。

    不这么处理会出现假通过：路由不存在时 FastAPI 返 404，
    恰好满足 `in (403, 404)` 这类断言 → 用例"通过"了（xpass），
    可接口其实根本没实现。这里用真实的路由匹配把这种情况挡掉。
    """
    if not _route_exists(method, path):
        pytest.xfail(f"接口未实现：{method} {path}")
    return client.request(method, path, **kwargs)


# ==================================================================
# 一、令牌层（契约 A1 v0.3）——今天已实现，必须通过
# ==================================================================


def test_token_roundtrip():
    """签发的令牌能通过校验，Principal.user_id 与签发时一致。"""
    principal = asyncio.run(get_principal(f"Bearer {issue_token(ID['user_a'])}"))

    assert principal.user_id == ID["user_a"]


def test_token_works_without_bearer_prefix():
    """不带 `Bearer ` 前缀也能识别——前缀不是安全边界，签名才是。"""
    principal = asyncio.run(get_principal(issue_token(ID["user_a"])))

    assert principal.user_id == ID["user_a"]


def test_token_tolerates_repeated_bearer_prefix():
    """夹具返回的是完整头值，讲义示例又习惯再套一层 `Bearer`，两种都得能用。"""
    principal = asyncio.run(
        get_principal(f"Bearer Bearer {issue_token(ID['user_a'])}")
    )

    assert principal.user_id == ID["user_a"]


def test_missing_authorization_returns_401():
    """没有凭据 → 401（不是 422）。"""
    with pytest.raises(HTTPException) as exc:
        asyncio.run(get_principal(None))

    assert exc.value.status_code == 401
    assert exc.value.detail["code"] == "unauthenticated"


def test_malformed_token_returns_401():
    """令牌格式不对 → 401。"""
    with pytest.raises(HTTPException) as exc:
        asyncio.run(get_principal("Bearer 不是一个令牌"))

    assert exc.value.status_code == 401
    assert exc.value.detail["code"] == "unauthenticated"


def test_expired_token_returns_401():
    """过期令牌 → 401。有效期由服务端验，不靠客户端自觉。"""
    expired = issue_token(ID["user_a"], ttl_seconds=-10)

    with pytest.raises(HTTPException) as exc:
        asyncio.run(get_principal(f"Bearer {expired}"))

    assert exc.value.status_code == 401
    assert exc.value.detail["code"] == "unauthenticated"


def test_tampered_signature_returns_401():
    """改签名 → 401。"""
    token = issue_token(ID["user_a"])
    body, _, signature = token.rpartition(".")
    tampered = f"{body}.{'0' * len(signature)}"

    with pytest.raises(HTTPException) as exc:
        asyncio.run(get_principal(f"Bearer {tampered}"))

    assert exc.value.status_code == 401


def test_raw_uuid_token_is_rejected():
    """**裸 users.id 当令牌必须被拒**——这正是契约 v0.3 要防的事。

    `users.id` 在测试夹具和仓库历史里是公开的，谁都能抄，
    所以它不能当凭据用（契约 A1 v0.3）。
    """
    with pytest.raises(HTTPException) as exc:
        asyncio.run(get_principal(f"Bearer {ID['admin_a']}"))

    assert exc.value.status_code == 401
    assert exc.value.detail["code"] == "unauthenticated"


def test_forged_payload_is_rejected():
    """**把载荷里的 user_id 换成 admin 的，签名还是原来那个 → 401。**

    这是伪造令牌的真实路径：攻击者手上有自己合法的令牌，
    改掉里面的 user_id 想冒充 admin，但没有密钥就签不出新的签名，
    所以签名一改就对不上。
    """
    legitimate = issue_token(ID["user_a"])
    _, _, signature = legitimate.rpartition(".")
    forged = f"{ID['admin_a']}.4102444800.{signature}"

    with pytest.raises(HTTPException) as exc:
        asyncio.run(get_principal(f"Bearer {forged}"))

    assert exc.value.status_code == 401


def test_principal_carries_no_role():
    """`Principal` 里没有 role——角色只能现查 memberships（契约 A3）。"""
    from app.auth.identity import Principal as RealPrincipal

    assert "role" not in RealPrincipal.__dataclass_fields__
