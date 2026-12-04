"""Day02 遗留 N1：账号登录 + 工作区成员管理（FR-001）。

守五件事：
1. 登录拿到的令牌与开发令牌**等价**——同一套 require()，不需要给新接口另开鉴权；
2. 登录失败不能泄露"邮箱是否存在"（状态码、错误码、文案三者都要一致）；
3. 口令摘要不外泄：任何响应体都不出现 password_hash；
4. 成员管理只有 admin 能做，且工作区不会失去最后一个 admin；
5. 撤权立即生效：被移出的人手里的令牌还在，但下一次请求就被拒。
"""

from __future__ import annotations

from uuid import uuid4

import psycopg
import pytest

from app.api import auth as auth_api
from app.auth import password as pw
from tests.conftest import _dsn

STRONG = "correct-horse-battery"
PASSWORD = "pw-" + uuid4().hex


def _register(client, email: str, password: str = STRONG, name: str = ""):
    return client.post(
        "/auth/register",
        json={"email": email, "password": password, "display_name": name},
    )


def _login(client, email: str, password: str):
    return client.post("/auth/login", json={"email": email, "password": password})


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def account(client):
    email = f"n1-{uuid4().hex[:10]}@example.com"
    response = _register(client, email, name="小五")
    assert response.status_code == 201, response.text
    return response.json()


def _user_id(headers: dict[str, str]) -> str:
    return headers["Authorization"].split(" ", 1)[1].rsplit(".", 2)[0]


# ---------------------------------------------------------------- 注册 / 登录


def test_register_returns_usable_token(client, account):
    body = account
    assert body["token_type"] == "Bearer"
    assert body["expires_in"] == auth_api.TOKEN_TTL_SECONDS
    assert body["user"]["email"].endswith("@example.com")
    assert body["user"]["display_name"] == "小五"
    assert body["user"]["workspaces"] == []  # 新账号不属于任何工作区

    me = client.get("/auth/me", headers=_bearer(body["token"]))
    assert me.status_code == 200
    assert me.json()["user_id"] == body["user"]["user_id"]


def test_login_token_works_with_existing_require(client, account):
    """登录令牌走的是同一套 require()：不是成员 → 写操作 403。"""
    token = _login(client, account["user"]["email"], STRONG).json()["token"]

    response = client.post(
        "/workspaces/11111111-1111-4111-8111-000000000001/knowledge-bases",
        headers=_bearer(token),
        json={"name": "x"},
    )
    assert response.status_code == 403
    assert response.json()["code"] == "forbidden"


def test_email_is_case_insensitive(client, account):
    email = account["user"]["email"]
    assert _login(client, email.upper(), STRONG).status_code == 200
    assert _register(client, email.upper()).status_code == 409


def test_wrong_password_is_401(client, account):
    response = _login(client, account["user"]["email"], "not-the-password")
    assert response.status_code == 401
    assert response.json()["code"] == "unauthenticated"


def test_login_does_not_reveal_whether_email_exists(client, account):
    """邮箱不存在与口令错误：状态码、错误码、文案必须完全一样。"""
    unknown = _login(client, f"ghost-{uuid4().hex[:8]}@example.com", "whatever-pw")
    wrong_pw = _login(client, account["user"]["email"], "not-the-password")

    assert unknown.status_code == wrong_pw.status_code == 401
    assert unknown.json()["code"] == wrong_pw.json()["code"]
    assert unknown.json()["message"] == wrong_pw.json()["message"]


def test_unknown_email_costs_a_hash(client, monkeypatch, account):
    """邮箱不存在时也要算一次 scrypt，否则响应时间会说明"这个邮箱没注册"。"""
    calls: list[str | None] = []
    real = pw.verify_password

    def spy(password, stored):
        calls.append(stored)
        return real(password, stored)

    monkeypatch.setattr(auth_api.pw, "verify_password", spy)
    _login(client, f"ghost-{uuid4().hex[:8]}@example.com", "whatever-pw")
    assert len(calls) == 1  # 存储值为空也调用：耗时来自真实计算

    monkeypatch.setattr(
        auth_api.pw, "hash_password", lambda p: calls.append("h") or "x"
    )
    _register(client, f"new-{uuid4().hex[:8]}@example.com")
    assert calls[-1] == "h"


@pytest.mark.parametrize(
    "payload",
    [
        {"email": "not-an-email", "password": STRONG},
        {"email": "a@b.c", "password": "short"},
        {"email": "   ", "password": STRONG},
    ],
)
def test_register_rejects_bad_input(client, payload):
    assert _register(client, **payload).status_code == 400


def test_login_is_rate_limited(client, monkeypatch):
    monkeypatch.setattr(auth_api, "LOGIN_MAX_FAILURES", 3)
    email = f"lim-{uuid4().hex[:8]}@example.com"
    _register(client, email)

    for _ in range(3):
        assert _login(client, email, "wrong-password").status_code == 401
    blocked = _login(client, email, STRONG)  # 口令对了也不行：先等窗口过去
    assert blocked.status_code == 429
    assert blocked.json()["code"] == "too_many_requests"

    # 限速按邮箱计，不影响别人
    other = _register(client, f"other-{uuid4().hex[:8]}@example.com").json()
    assert _login(client, other["user"]["email"], STRONG).status_code == 200


def test_password_hash_never_leaves_the_server(client, account):
    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT password_hash FROM users WHERE id = %s",
            (account["user"]["user_id"],),
        )
        stored = cur.fetchone()[0]

    assert stored and stored.startswith("scrypt$")
    assert stored not in str(account)
    assert "password_hash" not in account["user"]

    workspace = client.post(
        "/workspaces", headers=_bearer(account["token"]), json={"name": "泄漏检查"}
    ).json()
    client.post(
        f"/workspaces/{workspace['workspace_id']}/members",
        headers=_bearer(account["token"]),
        json={"email": account["user"]["email"], "role": "reader"},
    )
    listed = client.get(
        f"/workspaces/{workspace['workspace_id']}/members",
        headers=_bearer(account["token"]),
    )
    assert listed.status_code == 200
    assert stored not in listed.text
    assert "password_hash" not in listed.text


# ---------------------------------------------------------------- 口令哈希


def test_password_hash_is_salted_and_verifiable():
    first, second = pw.hash_password(STRONG), pw.hash_password(STRONG)
    assert first != second  # 每次随机盐：相同口令的摘要不相同
    assert pw.verify_password(STRONG, first)
    assert not pw.verify_password("other", first)
    assert not pw.verify_password(STRONG, None)
    assert not pw.verify_password(STRONG, "garbage")


# ---------------------------------------------------------------- 工作区


def test_create_workspace_makes_creator_admin(client, account):
    headers = _bearer(account["token"])
    created = client.post("/workspaces", headers=headers, json={"name": "  我的小组  "})
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["name"] == "我的小组"
    assert body["role"] == "admin"

    listed = client.get("/workspaces", headers=headers).json()
    assert [(w["workspace_id"], w["role"]) for w in listed] == [
        (body["workspace_id"], "admin")
    ]


def test_workspace_requires_authentication(client):
    assert client.get("/workspaces").status_code == 401
    assert client.post("/workspaces", json={"name": "x"}).status_code == 401
    assert client.get("/auth/me").status_code == 401
    assert _register(client, "x@y.z", "long-enough-pw").status_code in (201, 409)


# ---------------------------------------------------------------- 成员管理


@pytest.fixture
def team(client, account):
    """owner（admin）建工作区；worker、viewer 是另外两个账号。"""
    owner = account
    owner_headers = _bearer(owner["token"])
    workspace = client.post(
        "/workspaces", headers=owner_headers, json={"name": "成员管理"}
    ).json()["workspace_id"]

    people = {}
    for key in ("worker", "viewer"):
        email = f"{key}-{uuid4().hex[:8]}@example.com"
        people[key] = _register(client, email).json()
    return {"workspace": workspace, "owner": owner, **people}


def _base(workspace: str) -> str:
    return f"/workspaces/{workspace}/members"


def test_admin_can_invite_change_and_remove(client, team):
    headers = _bearer(team["owner"]["token"])
    base = _base(team["workspace"])

    invited = client.post(
        base,
        headers=headers,
        json={"email": team["worker"]["user"]["email"], "role": "contributor"},
    )
    assert invited.status_code == 201, invited.text
    assert invited.json()["role"] == "contributor"

    uid = team["worker"]["user"]["user_id"]
    assert (
        client.patch(base + f"/{uid}", headers=headers, json={"role": "reader"}).json()[
            "role"
        ]
        == "reader"
    )
    assert client.delete(base + f"/{uid}", headers=headers).status_code == 204
    assert len(client.get(base, headers=headers).json()) == 1  # 只剩 owner


def test_members_list_hides_nothing_but_needs_admin(client, team):
    headers = _bearer(team["owner"]["token"])
    base = _base(team["workspace"])
    client.post(base, headers=headers, json={"email": team["viewer"]["user"]["email"]})

    # reader 能看到自己所在的工作区，但看不了成员名单
    viewer = _bearer(team["viewer"]["token"])
    assert client.get("/workspaces", headers=viewer).status_code == 200
    assert client.get(base, headers=viewer).status_code == 403
    assert (
        client.post(
            base, headers=viewer, json={"email": team["worker"]["user"]["email"]}
        ).status_code
        == 403
    )

    assert client.get(base).status_code == 401


def test_inviting_unknown_email_is_404(client, team):
    response = client.post(
        _base(team["workspace"]),
        headers=_bearer(team["owner"]["token"]),
        json={"email": f"nobody-{uuid4().hex[:6]}@example.com"},
    )
    assert response.status_code == 404


def test_invalid_role_is_400(client, team):
    response = client.post(
        _base(team["workspace"]),
        headers=_bearer(team["owner"]["token"]),
        json={"email": team["worker"]["user"]["email"], "role": "boss"},
    )
    assert response.status_code == 400


def test_last_admin_cannot_be_demoted_or_removed(client, team):
    headers = _bearer(team["owner"]["token"])
    base = _base(team["workspace"])
    owner_id = team["owner"]["user"]["user_id"]

    assert (
        client.patch(
            base + f"/{owner_id}", headers=headers, json={"role": "reader"}
        ).status_code
        == 409
    )
    assert client.delete(base + f"/{owner_id}", headers=headers).status_code == 409


def test_removing_member_takes_effect_immediately(client, team, ids):
    """被移出的人：令牌还在签名也有效，但下一次读工作区资源就是 404。"""
    owner = _bearer(team["owner"]["token"])
    base = _base(team["workspace"])
    client.post(base, headers=owner, json={"email": team["worker"]["user"]["email"]})
    wid = team["workspace"]
    kb = client.post(
        f"/workspaces/{wid}/knowledge-bases", headers=owner, json={"name": "共享库"}
    )
    assert kb.status_code == 201

    worker = _bearer(team["worker"]["token"])
    assert (
        client.get(f"/workspaces/{wid}/knowledge-bases", headers=worker).status_code
        == 200
    )
    assert (
        client.delete(
            base + f"/{team['worker']['user']['user_id']}", headers=owner
        ).status_code
        == 204
    )

    after = client.get(f"/workspaces/{wid}/knowledge-bases", headers=worker)
    assert after.status_code == 404
    assert after.json()["code"] == "not_found"


def test_unknown_workspace_is_404(client, team):
    ghost = str(uuid4())
    assert (
        client.get(
            f"/workspaces/{ghost}/members", headers=_bearer(team["owner"]["token"])
        ).status_code
        == 404
    )
    assert (
        client.get(
            "/workspaces/not-a-uuid/members", headers=_bearer(team["owner"]["token"])
        ).status_code
        == 422
    )


def test_dev_token_still_works_alongside_accounts(client, tokens, ids):
    """兼容：本机签发的开发令牌不受影响——四个成员已写好的接口一行没改。"""
    response = client.get("/auth/me", headers={"Authorization": tokens["admin_a"]})
    assert response.status_code == 200
    assert response.json()["email"] is None
    assert response.json()["workspaces"][0]["role"] == "admin"
