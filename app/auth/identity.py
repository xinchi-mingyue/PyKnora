"""可信身份（契约 A1 / C2，v0.3 签名令牌）。

令牌由服务端签发并签名：``issue_token()`` 用 HMAC-SHA256 对
``"{user_id}.{expire_at_unix}"`` 计算签名，``get_principal()`` 验签 + 验有效期后
才得出 Principal。

- 禁止把 users.id 直接当令牌：该值在测试夹具和仓库历史中公开，无法作为凭据。
- Principal 只能由服务端从**已验证**的令牌推导，绝不能从请求体、查询参数或
  可伪造的请求头（如 X-User-Id）读取。

密钥来自环境变量 ``AUTH_SECRET``；读不到时退回开发默认值并打 WARNING（仅限本地开发）。
"""

import hashlib
import hmac
import logging
import os
import time
from dataclasses import dataclass

from fastapi import Depends, Header, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

import app.config  # noqa: F401  # 导入即加载 .env，把 AUTH_SECRET 补进 os.environ

logger = logging.getLogger(__name__)

# Swagger/OpenAPI 的标准 Bearer 方案：/docs 右上角会出现 Authorize 按钮。
# auto_error=False：缺头时不抛 403，交给下面的统一逻辑返回 401。
_bearer_scheme = HTTPBearer(auto_error=False)

_DEV_DEFAULT_SECRET = "pyknora-dev-secret-CHANGE-ME"
_SECRET: str | None = None


@dataclass(frozen=True)
class Principal:
    """已确认身份的请求者。user_id 来自服务端验证过的凭据。"""

    user_id: str


def _unauthorized(message: str) -> HTTPException:
    """契约 A2：未认证一律 401，错误体 {code, message}。"""
    return HTTPException(
        status_code=401,
        detail={"code": "unauthenticated", "message": message},
    )


def _get_secret() -> str:
    """读取签名密钥；只在没有设置 AUTH_SECRET 时警告一次。"""
    global _SECRET
    if _SECRET is None:
        env = os.environ.get("AUTH_SECRET")
        if env:
            _SECRET = env
        else:
            logger.warning(
                "[AUTH] 未设置 AUTH_SECRET，正在使用开发默认密钥——仅限本地开发，禁止用于任何共享环境"
            )
            _SECRET = _DEV_DEFAULT_SECRET
    return _SECRET


def _sign(payload: str, secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def issue_token(user_id: str, ttl_seconds: int = 3600) -> str:
    """签发一个带签名的访问令牌。

    格式：``{user_id}.{expire_at_unix}.{hmac_sha256_hex}``。
    """
    expire_at = int(time.time()) + ttl_seconds
    payload = f"{user_id}.{expire_at}"
    return f"{payload}.{_sign(payload, _get_secret())}"


async def get_principal(
    authorization: str = Header(""),
    bearer: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> Principal:
    """从 ``Authorization: Bearer <token>`` 解析出 Principal。

    两种入口取同一个头值：
      - `/docs` 右上角的 **Authorize** 按钮（HTTPBearer 方案，Swagger 自动加头）；
      - 普通请求的 ``authorization`` header。
    后者保留是为了兼容现有测试与直接调用；两者都没带时返回 401。

    验签和验有效期都通过才返回；缺失、格式错误、签名不对、已过期一律 401（不返回 422）。

    ``Bearer`` 前缀**可有可无、也可重复**：
      - 夹具 ``tokens`` 返回的是完整头值 ``"Bearer <token>"``；
      - 讲义 §8.3 的示例又习惯再套一层 ``f"Bearer {tokens['user_a']}"``。
    两种写法都要能用，所以这里循环剥离前缀；令牌本身仍要过签名校验，不降低安全性。
    """
    if isinstance(bearer, HTTPAuthorizationCredentials):
        authorization = f"{bearer.scheme} {bearer.credentials}"

    if not authorization or not authorization.strip():
        raise _unauthorized("缺少 Authorization 头")

    token = authorization.strip()
    while True:
        scheme, separator, rest = token.partition(" ")
        if separator and scheme.lower() == "bearer" and rest.strip():
            token = rest.strip()
            continue
        break

    if not token:
        raise _unauthorized("Authorization 头里没有令牌")

    # user_id 理论上可以含 "."，所以从右边切两刀
    parts = token.rsplit(".", 2)
    if len(parts) != 3:
        raise _unauthorized("令牌无效或已过期")
    user_id, expire_raw, signature = parts

    expected = _sign(f"{user_id}.{expire_raw}", _get_secret())
    if not hmac.compare_digest(expected, signature):
        raise _unauthorized("令牌无效或已过期")

    try:
        expire_at = int(expire_raw)
    except ValueError:
        raise _unauthorized("令牌无效或已过期") from None
    if time.time() > expire_at:
        raise _unauthorized("令牌无效或已过期")

    if not user_id:
        raise _unauthorized("令牌无效或已过期")

    return Principal(user_id=user_id)
