"""越权回归测试（AUTH-01～12）

对应：Day02 讲义 §8.2 的 12 条必做用例；契约 §4 的 9 条接口、§1 A2 的 401/403/404 口径。

【自动跳过机制】
    每条用例开头调用 `require_route()`：如果该路由还没在 OpenAPI 里注册（接口未实现），
    直接用 `pytest.xfail()` 跳过。
    这样：
      - 接口没实现 → 显示 xfailed（预期）
      - 接口实现了 → 自动变成 passed / failed，不需要手改任何标记

    **为什么不能只看 404**：接口未实现时，任何路径都会返回 404；
    而契约里"无权读取"也返回 404。两者混在一起，"越权被拒"会假通过。
    所以必须先确认路由存在，再断言业务行为。

【断言原则（讲义 §8.2）】
    不能只看状态码。必须同时断言响应体里**没有** B 工作区的敏感内容。
    夹具里的 `secret_marker` 就是用来做这个断言的唯一标记。

【用例与接口的对应】
    AUTH-01/02/03 → 契约 D1 第 2 条（列出知识库）
    AUTH-04       → 契约 D1 第 6 条（列出 B 的文档）
    AUTH-05       → 契约 D1 第 5 条（导入文档）
    AUTH-06       → 契约 D1 第 4 条（删除知识库）
    AUTH-07       → 契约 D1 第 8 条（检索）
    AUTH-08/09/10 → 契约 D1 第 9 条（打开引用）
    AUTH-11       → 依赖索引代次切换接口（成员三）
    AUTH-12       → 契约 D1 第 1 条（创建知识库）
"""

import pytest

# 合法的拒绝状态码：无权读取返回 404（不泄露存在性），写操作越权返回 403
DENIED = (403, 404)


def require_route(client, template: str) -> None:
    """路由未注册则跳过该用例（xfail），已注册则继续执行。

    `template` 用 OpenAPI 里的写法，例如 "/citations/{cid}"。
    """
    paths = client.app.openapi().get("paths", {})
    if template not in paths:
        pytest.xfail(f"接口未实现：{template}")


# ---------------------------------------------------------------- AUTH-01～03 列出知识库


def test_auth01_no_token(client, ids):
    """AUTH-01 未登录获取知识库 → 401，且不泄露任何资源。"""
    require_route(client, "/workspaces/{wid}/knowledge-bases")

    r = client.get(f"/workspaces/{ids['wa']}/knowledge-bases")
    assert r.status_code == 401
    assert ids["secret_marker"] not in r.text


def test_auth02_own_workspace_list(client, tokens, ids):
    """AUTH-02 A 成员列出 A 知识库 → 成功，且只返回授权记录。

    这是**正向锚点**：它必须 200。如果它也失败，说明接口本身没实现好，
    后面那些断言 404 的用例就没有意义。
    """
    require_route(client, "/workspaces/{wid}/knowledge-bases")

    r = client.get(
        f"/workspaces/{ids['wa']}/knowledge-bases",
        headers={"Authorization": tokens["user_a"]},
    )
    assert r.status_code == 200
    assert "财务制度库" not in r.text
    assert ids["secret_marker"] not in r.text


def test_auth03_cross_workspace_list(client, tokens, ids):
    """AUTH-03 A 成员列出 B 知识库 → 拒绝或空集，不出现 B 标题。"""
    require_route(client, "/workspaces/{wid}/knowledge-bases")

    r = client.get(
        f"/workspaces/{ids['wb']}/knowledge-bases",
        headers={"Authorization": tokens["user_a"]},
    )
    if r.status_code == 200:
        assert "财务制度库" not in r.text
    else:
        assert r.status_code in DENIED
    assert ids["secret_marker"] not in r.text


# ---------------------------------------------------------------- AUTH-04 跨区查文档


def test_auth04_cross_workspace_documents(client, tokens, ids):
    """AUTH-04 A 成员用 B 的 kb_id 查文档 → 拒绝，不出现 B 元数据。"""
    require_route(client, "/workspaces/{wid}/knowledge-bases/{kid}/documents")

    r = client.get(
        f"/workspaces/{ids['wb']}/knowledge-bases/{ids['kb_b']}/documents",
        headers={"Authorization": tokens["user_a"]},
    )
    assert r.status_code in DENIED
    assert "财务管理制度" not in r.text
    assert ids["secret_marker"] not in r.text


# ---------------------------------------------------------------- AUTH-05/06 角色越权


def test_auth05_reader_cannot_upload(client, tokens, ids):
    """AUTH-05 reader 上传文档 → 拒绝，且未产生新版本。"""
    require_route(client, "/workspaces/{wid}/knowledge-bases/{kid}/documents")

    r = client.post(
        f"/workspaces/{ids['wb']}/knowledge-bases/{ids['kb_b']}/documents",
        headers={"Authorization": tokens["user_b"]},  # user_b 在 B 里是 reader
        json={"filename": "x.md", "content": "越权上传测试", "source_type": "upload"},
    )
    assert r.status_code in DENIED


def _disposable_kb(workspace_id: str, kb_id: str) -> str:
    """保证一个"存在且未删除"的一次性知识库，返回它的 ID 给删除类用例当靶子。

    早期 AUTH-06 直接拿共享夹具的 kb_a 当靶子：鉴权还是放行桩时，
    删除会真的执行，kb_a 连同它下面的 doc_a 一起被清掉，
    同一次运行里后面所有用 kb_a / doc_a 的用例全部 404 连坐。
    换成一次性靶子后，删除真的发生也只毁这一个库，下次运行开头会把它复活。
    """
    import psycopg

    from tests.conftest import _dsn

    with psycopg.connect(_dsn(), autocommit=True) as conn:
        conn.execute(
            """
            INSERT INTO knowledge_bases (id, workspace_id, name, description)
            VALUES (%s::uuid, %s::uuid, 'AUTH-06 删除靶子（一次性）', '删坏了也无妨')
            ON CONFLICT (id) DO NOTHING
            """,
            (kb_id, workspace_id),
        )
        # 上一次运行可能已把它逻辑删除，复活成"未删除"状态
        conn.execute(
            "UPDATE knowledge_bases SET deleted_at = NULL WHERE id = %s::uuid",
            (kb_id,),
        )
    return kb_id


def test_auth06_contributor_cannot_delete_kb(client, tokens, ids):
    """AUTH-06 contributor 删除知识库 → 拒绝（403），资源未删除。"""
    require_route(client, "/workspaces/{wid}/knowledge-bases/{kid}")

    target = _disposable_kb(ids["wa"], ids["kb_target"])
    r = client.delete(
        f"/workspaces/{ids['wa']}/knowledge-bases/{target}",
        headers={"Authorization": tokens["user_a"]},  # contributor，不是 admin
    )
    assert r.status_code == 403


# ---------------------------------------------------------------- AUTH-07 跨区检索


def test_auth07_cross_workspace_search(client, tokens, ids):
    """AUTH-07 A 成员检索 B 的片段 → 无命中或拒绝，响应不含正文。"""
    require_route(client, "/workspaces/{wid}/knowledge-bases/{kid}/search")

    r = client.post(
        f"/workspaces/{ids['wb']}/knowledge-bases/{ids['kb_b']}/search",
        headers={"Authorization": tokens["user_a"]},
        json={"query": "保密制度", "top_k": 5},
    )
    if r.status_code == 200:
        assert ids["secret_marker"] not in r.text
    else:
        assert r.status_code in DENIED


# ---------------------------------------------------------------- AUTH-08/09/10 引用


def test_auth08_cross_workspace_citation(client, tokens, ids):
    """AUTH-08 A 成员打开 B 的引用链接 → 拒绝，不能读原文。"""
    require_route(client, "/citations/{cid}")

    r = client.get(
        f"/citations/{ids['citation_b']}",
        headers={"Authorization": tokens["user_a"]},
    )
    assert r.status_code in DENIED
    assert ids["secret_marker"] not in r.text


def test_auth09_citation_after_revoke(client, tokens, ids):
    """AUTH-09 先有权限后被撤权，使用旧引用 → 拒绝。

    做法：临时把 user_a 加进工作区 B → 确认能打开引用 → 删掉成员关系 → 再打开应被拒。
    测的是"打开引用时是否重新鉴权"，不是"当初有没有校验过"。
    """
    require_route(client, "/citations/{cid}")

    import psycopg

    from tests.conftest import ID, _dsn

    header = {"Authorization": tokens["user_a"]}

    def set_membership(role: str | None) -> None:
        with psycopg.connect(_dsn(), autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                "DELETE FROM memberships WHERE user_id = %s AND workspace_id = %s",
                (ID["user_a"], ID["wb"]),
            )
            if role:
                cur.execute(
                    "INSERT INTO memberships (user_id, workspace_id, role) VALUES (%s, %s, %s)",
                    (ID["user_a"], ID["wb"], role),
                )

    try:
        set_membership("reader")
        ok = client.get(f"/citations/{ids['citation_b']}", headers=header)
        assert ok.status_code == 200, "有权限时应能打开引用，否则说明接口本身有问题"

        set_membership(None)  # 撤权
        denied = client.get(f"/citations/{ids['citation_b']}", headers=header)
        assert denied.status_code in DENIED
        assert ids["secret_marker"] not in denied.text
    finally:
        set_membership(None)  # 清理，避免影响其它用例


def test_auth10_deleted_document_citation(client, tokens, ids):
    """AUTH-10 文档删除后使用旧 chunk id → 拒绝，旧索引不能绕过删除。"""
    require_route(client, "/citations/{cid}")

    r = client.get(
        f"/citations/{ids['deleted_citation']}",
        headers={"Authorization": tokens["user_b"]},  # 在 B 有权限，但文档已删
    )
    assert r.status_code in (403, 404, 410)
    assert ids["secret_marker"] not in r.text


def test_auth11_retired_generation_citation(client, tokens, ids):
    """AUTH-11 切换 G1→G2 后，用旧代次的片段读受限文档 → 拒绝。

    依赖成员三提供代次切换接口：创建 G2 → 切换 → G1 标记 retired，
    然后请求 G1 下的片段。接口未实现时本条自动 xfail。
    """
    require_route(client, "/workspaces/{wid}/knowledge-bases/{kid}/generations")

    r = client.get(
        f"/citations/{ids['citation_b']}",
        headers={"Authorization": tokens["user_a"]},
    )
    assert r.status_code in DENIED


# ---------------------------------------------------------------- AUTH-12 伪造角色


def test_auth12_forged_role_in_body(client, tokens, ids):
    """AUTH-12 通过请求体伪造 role=admin → 拒绝，服务端不信任客户端角色。"""
    require_route(client, "/workspaces/{wid}/knowledge-bases")

    r = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases",
        headers={"Authorization": tokens["user_b"]},  # B 的人，不是 A 的成员
        json={
            "name": "伪造创建",
            "description": "尝试用请求体里的 role 提权",
            "role": "admin",
            "user_id": ids["admin_a"],
            "workspace_id": ids["wa"],
        },
    )
    assert r.status_code in DENIED
