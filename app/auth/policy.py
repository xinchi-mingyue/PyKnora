"""统一鉴权入口（契约 A4 / C2）。

⚠️ 波次 1 的假鉴权桩：require() 直接放行，**没有查 memberships、没有判角色**。
   下午由成员一实现真实校验，并落定 A2 的三档语义：
     - 无权读取 → 404（避免用状态码探测资源是否存在）
     - 无权写操作（reader 想删除等）→ 403
     - 未认证 → 401

调用顺序（成员一实现时必须遵守）：
    认证 → 查库取出 resource_workspace_id（不信任 URL 里的 wid）→ 查 memberships → 校验 action
"""

import logging

from app.auth.identity import Principal

logger = logging.getLogger(__name__)


async def require(
    principal: Principal, resource_workspace_id: str, action: str
) -> None:
    """校验 principal 能否对目标工作区执行 action。

    桩实现：无条件放行，只打一条 WARNING 让人看见。
    """
    logger.warning(
        "[STUB] 权限校验被跳过：user=%s ws=%s action=%s",
        principal.user_id,
        resource_workspace_id,
        action,
    )
    return
