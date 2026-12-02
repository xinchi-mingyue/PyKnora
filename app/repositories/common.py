"""仓储层共用的小工具（成员一）。

只放"每个仓储都要用"的东西，避免重复；**不放业务判断**。
"""

from __future__ import annotations

import uuid


def as_uuid(value: str | uuid.UUID | None) -> uuid.UUID | None:
    """把字符串 ID 转成 `uuid.UUID`；非法或为空返回 None。

    为什么必须有这一步：psycopg3 默认把 `str` 当 `unknown` 发给 PostgreSQL，
    一个非法 UUID 字符串会让数据库抛 `invalid input syntax for type uuid`（→ 500）。
    用户可控的路径参数（wid / kid / cid）必须先过这一关，
    非法值一律按"不存在"处理，而不是把数据库错误抛给客户端。
    """
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    try:
        return uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None
