"""账号登录接口（Day02 遗留 N1，FR-001）。

三条路径：
- `POST /auth/register`  建账号，直接返回令牌
- `POST /auth/login`     邮箱 + 口令换令牌
- `GET  /auth/me`        当前身份与它参与的工作区

与既有鉴权的关系：这里**只多了一种拿到令牌的方式**。
令牌格式、`get_principal()`、`require()` 一律不变——本机签发的开发令牌（`issue_token()`）
仍然有效，四个人已写好的接口一行不用改。

安全口径：
- 登录失败一律 401 `unauthenticated`，文案不区分"邮箱不存在"与"口令错误"（防枚举）；
  邮箱不存在时也照样算一次 scrypt，响应时间与口令错误一致。
- 连续失败限速（进程内计数，见 `_RateLimiter`），超限 429 `too_many_requests`。
- 响应里永不出现 `password_hash`。
"""

from __future__ import annotations

import os
import re
import time

from fastapi import APIRouter, Depends, HTTPException
from psycopg import Connection
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, Field

from app import errors
from app.auth import password as pw
from app.auth.identity import Principal, get_principal, issue_token
from app.db import get_db
from app.repositories import users as users_repo

router = APIRouter(prefix="/auth", tags=["auth"])

# 令牌有效期（秒）。可用环境变量覆盖；默认与 issue_token() 的 1 小时一致。
TOKEN_TTL_SECONDS = int(os.environ.get("AUTH_TOKEN_TTL_SECONDS") or 3600)

# 登录限速：同一邮箱在窗口期内最多失败这么多次
LOGIN_MAX_FAILURES = int(os.environ.get("AUTH_LOGIN_MAX_FAILURES") or 10)
LOGIN_WINDOW_SECONDS = int(os.environ.get("AUTH_LOGIN_WINDOW_SECONDS") or 300)

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
ROLES = ("admin", "contributor", "reader")


class _RateLimiter:
    """进程内的失败计数器：{邮箱: [(失败时刻, ...)]}。

    只在单进程内有意义（P0 是单进程 uvicorn）。多实例时要换成 Redis，
    这一点与跨进程取消失效是同一个已知限制。
    """

    def __init__(self) -> None:
        self._failures: dict[str, list[float]] = {}

    def _prune(self, key: str, now: float) -> None:
        """丢掉窗口外的旧记录；全过期就删键，避免字典无限长大。"""
        recent = [
            t for t in self._failures.get(key, []) if now - t < LOGIN_WINDOW_SECONDS
        ]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)

    def blocked(self, key: str) -> bool:
        now = time.monotonic()
        self._prune(key, now)
        return len(self._failures.get(key, [])) >= LOGIN_MAX_FAILURES

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        self._prune(key, now)
        # 必须写回字典：第一次失败时键还不存在，只往临时列表里 append 会把这次失败丢掉
        self._failures.setdefault(key, []).append(now)

    def clear(self, key: str) -> None:
        self._failures.pop(key, None)


_limiter = _RateLimiter()


class RegisterRequest(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=1024)
    display_name: str = Field(default="", max_length=50)


class LoginRequest(BaseModel):
    email: str = Field(min_length=1, max_length=254)
    password: str = Field(min_length=1, max_length=1024)


def _normalize_email(raw: str) -> str:
    email = raw.strip().lower()
    if not _EMAIL_RE.fullmatch(email):
        raise errors.invalid_input("邮箱格式不正确")
    return email


def _session(conn: Connection, user: dict) -> dict:
    """签发令牌并组装响应。`user` 是仓储层返回的行（含 password_hash，不外泄）。"""
    token = issue_token(str(user["id"]), ttl_seconds=TOKEN_TTL_SECONDS)
    return {
        "token": token,
        "token_type": "Bearer",
        "expires_in": TOKEN_TTL_SECONDS,
        "user": {
            "user_id": str(user["id"]),
            "email": user["email"],
            "display_name": user["display_name"] or user["email"] or "",
            "workspaces": users_repo.list_workspaces_of(conn, str(user["id"])),
        },
    }


@router.post("/register", status_code=201, summary="注册账号并返回令牌")
def register(
    body: RegisterRequest,
    conn: Connection = Depends(get_db),
) -> dict:
    email = _normalize_email(body.email)
    weak = pw.is_strong_enough(body.password)
    if weak:
        raise errors.invalid_input(weak)

    # savepoint：唯一键冲突只会中止 savepoint，连接还能继续用
    try:
        with conn.transaction():
            user = users_repo.create_user(
                conn,
                email=email,
                password_hash=pw.hash_password(body.password),
                display_name=body.display_name.strip() or None,
            )
    except UniqueViolation as exc:
        raise errors.conflict("该邮箱已注册") from exc

    return _session(conn, user)


@router.post("/login", summary="邮箱 + 口令登录")
def login(
    body: LoginRequest,
    conn: Connection = Depends(get_db),
) -> dict:
    # 邮箱格式不对也照常走完校验流程，不在这里提前返回——提前返回本身就是"这个邮箱不合法"的信号
    email = body.email.strip().lower()
    well_formed = bool(_EMAIL_RE.fullmatch(email))
    key = email if well_formed else ""

    if _limiter.blocked(key):
        raise errors.api_error(429, "too_many_requests", "登录尝试过于频繁，请稍后再试")

    user = users_repo.get_user_by_email(conn, email) if well_formed else None
    if not pw.verify_password(body.password, user["password_hash"] if user else None):
        _limiter.record_failure(key)
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthenticated", "message": "邮箱或密码错误"},
        )

    _limiter.clear(key)
    assert user is not None  # 口令校验通过意味着账号必存在
    return _session(conn, user)


@router.get("/me", summary="当前身份与参与的工作区")
def me(
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    user = users_repo.get_user(conn, principal.user_id)
    if user is None:
        # 令牌签名有效，但用户行已不存在（比如被清库）
        raise HTTPException(
            status_code=401,
            detail={"code": "unauthenticated", "message": "用户不存在，请重新登录"},
        )
    return {
        "user_id": str(user["id"]),
        "email": user["email"],
        "display_name": user["display_name"] or user["email"] or "",
        "workspaces": users_repo.list_workspaces_of(conn, principal.user_id),
    }
