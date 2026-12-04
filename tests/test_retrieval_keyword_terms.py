"""keyword_terms 模式：关键词 OR 召回 + 命中词数排序（成员五）。

与 fusion 共用抽词（_fusion_terms），区别只在打分：不调用 similarity()，
因此不依赖 pg_trgm。三条底线：
1. 不能绕过授权、不能绕过版本范围
2. 抽词失败的坏输入退化为整句 ILIKE，不 500
3. 不传 mode 的调用方仍是 keyword（Day02 行为）
"""

from app.repositories import indexing
from app.repositories.indexing import search_chunks


def _search(client, tokens, ids, *, wid="wa", kid="kb_a", token="user_a", **body):
    return client.post(
        f"/workspaces/{ids[wid]}/knowledge-bases/{ids[kid]}/search",
        headers={"Authorization": tokens[token]},
        json=body,
    )


def test_keyword_terms_recalls_natural_language_query(client, tokens, ids):
    """整句不会原样出现在正文里：keyword 为空，keyword_terms 靠关键词召回。"""
    query = "普通员工一线城市出差住宿报销上限是多少"
    keyword = _search(client, tokens, ids, query=query).json()["items"]
    items = _search(client, tokens, ids, query=query, mode="keyword_terms").json()[
        "items"
    ]
    assert keyword == []
    assert items
    assert "住宿报销上限为每天 500 元" in items[0]["snippet"]


def test_keyword_terms_score_is_hit_ratio_in_order(client, tokens, ids):
    items = _search(
        client, tokens, ids, query="住宿报销上限多少", mode="keyword_terms"
    ).json()["items"]
    scores = [i["score"] for i in items]
    assert scores and scores == sorted(scores, reverse=True)
    assert all(isinstance(s, float) and 0.0 < s <= 1.0 for s in scores)


def test_keyword_terms_sql_never_calls_similarity():
    """纯关键词路线的立身之本：SQL 里不能出现 pg_trgm 的函数。"""
    sql = indexing._KEYWORD_TERMS_SEARCH_SQL.lower()
    assert "similarity(" not in sql
    assert "ilike" in sql


def test_keyword_terms_falls_back_to_whole_sentence_match(monkeypatch):
    """抽词失败 → 整句 ILIKE，仍然不碰 similarity()。"""
    seen: list[str] = []

    class _Cur:
        def cursor(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def execute(self, sql, params):
            seen.append(sql)

        def fetchall(self):
            return []

    monkeypatch.setattr(indexing, "_fusion_terms", lambda *a, **k: [])
    assert search_chunks(_Cur(), "g", ["v"], "？？！", 5, mode="keyword_terms") == []
    assert len(seen) == 1
    assert "similarity(" not in seen[0].lower()
    assert seen[0] is indexing._KEYWORD_SEARCH_SQL


def test_keyword_terms_cannot_bypass_authorization(client, tokens, ids):
    r = _search(
        client,
        tokens,
        ids,
        wid="wb",
        kid="kb_b",
        token="user_a",
        query="保密制度",
        mode="keyword_terms",
    )
    assert r.status_code in (403, 404)
    assert ids["secret_marker"] not in r.text


def test_keyword_terms_respects_version_scope(client, tokens, ids):
    r = _search(
        client,
        tokens,
        ids,
        wid="wb",
        kid="kb_b",
        token="user_b",
        query="B工作区保密制度正文",
        mode="keyword_terms",
    )
    assert r.status_code == 200
    chunk_ids = [i["chunk_id"] for i in r.json()["items"]]
    assert ids["chunk_b"] in chunk_ids
    assert ids["deleted_citation"] not in chunk_ids
