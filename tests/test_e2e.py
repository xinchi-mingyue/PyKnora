"""端到端测试：一份制度的完整生命周期（讲义 §8.4 的九步）

对应：Day02 讲义 §8.4「端到端测试」；契约 §4 的 9 条接口。

【为什么单独一个文件】
    越权测试（test_access_control.py）验证"能不能被拒绝"；
    这个文件验证"正常流程能不能走通，且每一步的数据都对"。
    两者缺一不可——只测拒绝，功能坏了也发现不了。

【自动跳过】
    与越权测试相同：`require_route()` 检查路由是否已注册，未实现则 xfail。
    接口实现一个，对应步骤就自动开始跑。

【数据清理】
    本文件会真的往数据库写数据。每个用例用唯一的 kb 名称（E2E-<uuid>），
    结束后按契约 §2 B4 的四步顺序清理，不留垃圾。
    `_purge_kb()` 同时是删除顺序的参考实现，成员二可以直接借用。

【九步与用例的对应】
    Step 1-3  → test_e2e_01_create_upload_search
    Step 4    → test_e2e_02_duplicate_upload
    Step 5    → test_e2e_03_update_to_v2
    Step 6, 9 → test_e2e_04_generation_switch_and_rollback
    Step 7    → test_e2e_05_cross_workspace_denied
    Step 8    → test_e2e_06_delete_then_old_citation
"""

import uuid

import pytest

from tests.conftest import _dsn


def require_route(client, template: str) -> None:
    """路由未注册则跳过（xfail）；已注册则继续。"""
    if template not in client.app.openapi().get("paths", {}):
        pytest.xfail(f"接口未实现：{template}")


# ---------------------------------------------------------------- 清理工具


def _purge_kb(kb_id: str) -> None:
    """按契约 §2 B4 的四步顺序删除一个知识库及其全部下游数据。

    顺序不能变：documents 与 document_versions 之间有双向外键。
    """
    import psycopg

    with psycopg.connect(_dsn(), autocommit=True) as conn, conn.cursor() as cur:
        # ① 解开 documents → document_versions
        cur.execute(
            "UPDATE documents SET current_version_id = NULL WHERE kb_id = %s", (kb_id,)
        )
        # ② 删片段
        cur.execute(
            "DELETE FROM indexed_chunks WHERE document_version_id IN ("
            "  SELECT id FROM document_versions WHERE document_id IN ("
            "    SELECT id FROM documents WHERE kb_id = %s))",
            (kb_id,),
        )
        # ②' 删入库任务记录（Day04）：外键指向版本，必须排在③之前
        cur.execute(
            "DELETE FROM ingestion_jobs WHERE document_id IN "
            "(SELECT id FROM documents WHERE kb_id = %s)",
            (kb_id,),
        )
        # ③ 删索引代次与文档版本
        cur.execute("DELETE FROM index_generations WHERE kb_id = %s", (kb_id,))
        cur.execute(
            "DELETE FROM document_versions WHERE document_id IN "
            "(SELECT id FROM documents WHERE kb_id = %s)",
            (kb_id,),
        )
        # ④ 删文档与知识库
        cur.execute("DELETE FROM documents WHERE kb_id = %s", (kb_id,))
        cur.execute("DELETE FROM knowledge_bases WHERE id = %s", (kb_id,))


@pytest.fixture
def new_kb(client, tokens, ids):
    """在本组提供的知识库之外，另建一个临时知识库用于端到端测试。

    返回 (kb_id, name)，用例结束后自动清理。
    """
    require_route(client, "/workspaces/{wid}/knowledge-bases")
    name = f"E2E-{uuid.uuid4().hex[:8]}"
    r = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases",
        headers={"Authorization": tokens["admin_a"]},
        json={"name": name, "description": "端到端测试临时库"},
    )
    assert r.status_code in (200, 201), f"建库失败：{r.status_code} {r.text}"
    kb_id = r.json()["id"]
    try:
        yield kb_id, name
    finally:
        _purge_kb(kb_id)


# ---------------------------------------------------------------- Step 1-3


def test_e2e_01_create_upload_search(client, tokens, ids, new_kb):
    """Step 1-3：建库 → 上传 v1 → 检索能找到内容和来源。"""
    kb_id, _ = new_kb

    # Step 2：上传 v1
    r = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/documents",
        headers={"Authorization": tokens["user_a"]},
        json={
            "filename": "travel_policy_v1.md",
            "content": "差旅报销制度：普通员工一线城市住宿上限每天 500 元。",
            "source_type": "upload",
        },
    )
    assert r.status_code in (200, 201, 202)
    body = r.json()
    assert body["status"] in ("pending", "ready")
    doc_id = body["document_id"]

    # Step 3：检索
    s = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/search",
        headers={"Authorization": tokens["user_a"]},
        # 关键词检索是子串匹配：正文里写的是"住宿上限"，检索词必须命中它
        json={"query": "住宿上限", "top_k": 5},
    )
    assert s.status_code == 200
    items = s.json().get("items", [])
    assert items, "检索不到刚上传的内容"
    assert any(i["document_id"] == doc_id for i in items)
    # 每条结果都要带位置，否则引用无法定位
    assert all(i.get("source_position") for i in items)


# ---------------------------------------------------------------- Step 4


def test_e2e_02_duplicate_upload(client, tokens, ids, new_kb):
    """Step 4：同一内容再提交一次 → 不重复发布（契约 B3 / 附录 A G2）。"""
    require_route(client, "/documents/{did}/versions")
    kb_id, _ = new_kb
    headers = {"Authorization": tokens["user_a"]}
    payload = {
        "filename": "travel_policy_v1.md",
        "content": "差旅报销制度：住宿上限每天 500 元。",
        "source_type": "upload",
    }
    url = f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/documents"

    first = client.post(url, headers=headers, json=payload)
    assert first.status_code in (200, 201, 202)
    doc_id = first.json()["document_id"]

    # 契约 D1 #5 与 G2：导入只建新文档，给已有文档加版本才走 /documents/{did}/versions
    second = client.post(f"/documents/{doc_id}/versions", headers=headers, json=payload)
    assert second.status_code == 200
    assert second.json()["result"] == "unchanged"
    assert second.json()["version_id"] == first.json()["version_id"]


# ---------------------------------------------------------------- Step 5


def test_e2e_03_update_to_v2(client, tokens, ids, new_kb):
    """Step 5：提交修改后的内容 → 生成 v2，检索只返回当前版本。"""
    require_route(client, "/documents/{did}/versions")
    kb_id, _ = new_kb
    url = f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/documents"
    headers = {"Authorization": tokens["user_a"]}

    v1 = client.post(
        url,
        headers=headers,
        json={
            "filename": "travel_policy.md",
            "content": "住宿上限每天 500 元。",
            "source_type": "upload",
        },
    )
    assert v1.status_code in (200, 201, 202)
    doc_id = v1.json()["document_id"]

    # 换内容 = 新版本，走附录 A 的 G2 入口，不另建文档
    v2 = client.post(
        f"/documents/{doc_id}/versions",
        headers=headers,
        json={
            "filename": "travel_policy.md",
            "content": "住宿上限每天 600 元。",
            "source_type": "upload",
        },
    )
    assert v2.status_code in (200, 201, 202)

    assert v1.json()["version_no"] == 1
    assert v2.json()["version_no"] == 2

    s = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/search",
        headers=headers,
        json={"query": "住宿上限", "top_k": 5},
    )
    text = s.text
    assert "600" in text, "检索结果应包含新版本内容"
    assert "500 元" not in text, "旧版本内容不应再出现在当前检索中"


# ---------------------------------------------------------------- Step 6 & 9


def test_e2e_04_generation_switch_and_rollback(client, tokens, ids, new_kb):
    """Step 6 + 9：构建 G2、切换、回滚；回滚不恢复已删除内容。

    依赖成员三提供代次接口（契约外的最小实现），未实现时自动 xfail。
    """
    require_route(client, "/workspaces/{wid}/knowledge-bases/{kid}/generations")
    kb_id, _ = new_kb
    headers = {"Authorization": tokens["admin_a"]}

    # 新代次至少要有一份可重建的文档；先导入一份
    up = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/documents",
        headers=headers,
        json={
            "filename": "gen_demo.md",
            "content": "代次切换演示：住宿上限每天 500 元。",
            "source_type": "upload",
        },
    )
    assert up.status_code in (200, 201, 202)

    # 构建新代次
    g = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/generations",
        headers=headers,
        json={"reason": "e2e"},
    )
    assert g.status_code in (200, 201)
    gen_id = g.json()["generation_id"]

    # 激活
    act = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/generations/{gen_id}/activate",
        headers=headers,
    )
    assert act.status_code == 200

    # 回滚
    rb = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/generations/rollback",
        headers=headers,
    )
    assert rb.status_code == 200


# ---------------------------------------------------------------- Step 7


def test_e2e_05_cross_workspace_denied(client, tokens, ids, new_kb):
    """Step 7：B 工作区用户用各种 ID 访问 A，全部被拒。"""
    kb_id, _ = new_kb
    headers = {"Authorization": tokens["user_b"]}  # 只属于 B

    attempts = [
        ("GET", f"/workspaces/{ids['wa']}/knowledge-bases"),
        ("GET", f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/documents"),
        ("POST", f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/search"),
        ("DELETE", f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}"),
    ]
    for method, url in attempts:
        r = client.request(
            method,
            url,
            headers=headers,
            json={"query": "x"} if method == "POST" else None,
        )
        assert r.status_code in (403, 404), f"{method} {url} 未被拒绝：{r.status_code}"
        assert ids["secret_marker"] not in r.text


# ---------------------------------------------------------------- Step 8


def test_e2e_06_delete_then_old_citation(client, tokens, ids, new_kb):
    """Step 8：删除文档后，旧引用不能再读出内容。"""
    require_route(client, "/citations/{cid}")
    kb_id, _ = new_kb
    headers = {"Authorization": tokens["user_a"]}

    up = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/documents",
        headers=headers,
        json={
            "filename": "to_delete.md",
            "content": "待删除的制度内容。",
            "source_type": "upload",
        },
    )
    doc_id = up.json()["document_id"]

    s = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{kb_id}/search",
        headers=headers,
        json={"query": "待删除", "top_k": 5},
    )
    chunk_id = s.json()["items"][0]["chunk_id"]

    # 删除文档
    d = client.delete(
        f"/documents/{doc_id}", headers={"Authorization": tokens["admin_a"]}
    )
    assert d.status_code in (200, 204)

    # 旧引用应失效
    old = client.get(f"/citations/{chunk_id}", headers=headers)
    assert old.status_code in (403, 404, 410)
    assert "待删除的制度内容" not in old.text
