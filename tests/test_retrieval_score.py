"""M3-1：检索分数与模式开关（成员三）。

三条底线：
1. 不传 mode 时行为与改造前一致（keyword，score 恒为 null）
2. trgm 模式返回真实分数且降序
3. mode 是"换排序"，不是"换权限"——不能绕过授权，也不能绕过版本范围

夹具与 AUTH-07 共用 conftest：A_TEXT 含"住宿报销上限为每天 500 元"，
所以 keyword 与 trgm 都能命中，可以直接对比两种模式。
"""


def _search(client, tokens, ids, *, wid="wa", kid="kb_a", token="user_a", **body):
    return client.post(
        f"/workspaces/{ids[wid]}/knowledge-bases/{ids[kid]}/search",
        headers={"Authorization": tokens[token]},
        json=body,
    )


def test_keyword_mode_is_default(client, tokens, ids):
    """不传 mode → 与改造前完全一致：能命中，但没有分数。"""
    r = _search(client, tokens, ids, query="住宿报销上限")
    assert r.status_code == 200
    items = r.json()["items"]
    assert items, "keyword 模式应命中 A_TEXT（含“住宿报销上限为每天 500 元”）"
    assert [i["score"] for i in items] == [None] * len(items)


def test_trgm_mode_returns_descending_scores(client, tokens, ids):
    r = _search(client, tokens, ids, query="住宿报销上限多少", mode="trgm")
    assert r.status_code == 200
    items = r.json()["items"]
    assert items
    scores = [i["score"] for i in items]
    assert all(isinstance(s, float) for s in scores)
    assert scores == sorted(scores, reverse=True)
    assert all(0.0 <= s <= 1.0 for s in scores)


def test_min_score_can_empty_the_result(client, tokens, ids):
    """min_score 收紧到 0.99：keyword 能命中的题，trgm 也应被过滤成空。"""
    r = _search(client, tokens, ids, query="住宿报销上限", mode="trgm", min_score=0.99)
    assert r.status_code == 200
    assert r.json()["items"] == []


def test_unknown_mode_is_rejected(client, tokens, ids):
    """mode 是枚举，非法值应由 Pydantic 挡在 422，不能进到 SQL。"""
    r = _search(client, tokens, ids, query="住宿报销", mode="vector")
    assert r.status_code == 422


def test_trgm_cannot_bypass_authorization(client, tokens, ids):
    """A 的凭证 + trgm 请求 B 的 kb：仍要 404，且不泄露 B 的正文。"""
    r = _search(
        client,
        tokens,
        ids,
        wid="wb",
        kid="kb_b",
        token="user_a",
        query="保密制度",
        mode="trgm",
    )
    assert r.status_code in (403, 404)
    assert ids["secret_marker"] not in r.text


def test_trgm_respects_version_scope(client, tokens, ids):
    """已删除文档的片段即使字面更匹配，也不能被 trgm 捞出来。"""
    r = _search(
        client,
        tokens,
        ids,
        wid="wb",
        kid="kb_b",
        token="user_b",
        query="B工作区保密制度正文",
        mode="trgm",
    )
    assert r.status_code == 200
    chunk_ids = [i["chunk_id"] for i in r.json()["items"]]
    assert ids["chunk_b"] in chunk_ids
    assert ids["deleted_citation"] not in chunk_ids
