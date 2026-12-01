"""可信身份（契约 A1 / C2）。

⚠️ 波次 1 的假鉴权桩：只从 Authorization 头里取出一个字符串当 user_id，
   **完全没有校验令牌真伪**。下午由成员一换成真实实现（验签 + 过期 + 会话）。

契约 A1 的唯一原则依然适用：Principal 只能由服务端从已验证的令牌推导，
绝不能从请求体、查询参数或可伪造的请求头（如 X-User-Id）读取。
"""

import logging
from dataclasses import dataclass

from fastapi import Header, HTTPException

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Principal:
    """已确认身份的请求者。user_id 来自服务端验证过的凭据。"""

    user_id: str


async def get_principal(authorization: str | None = Header(None)) -> Principal:
    """从 `Authorization: Bearer <token>` 解析出 Principal。

    桩实现：把 Bearer 后面的字符串直接当 user_id，不做任何校验。
    缺失或格式不对时按契约 A2 返回 401。
    """
    if not authorization or not authorization.lower().startswith("bearer "):
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthenticated", "message": "缺少或格式错误的 Authorization 头"},
        )

    uid = authorization[len("bearer ") :].strip()
    if not uid:
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthenticated", "message": "Authorization 头里没有令牌"},
        )

    logger.warning("[STUB] 假鉴权生效：未校验令牌，user_id=%s", uid)
    return Principal(user_id=uid)
