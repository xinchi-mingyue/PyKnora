"""M3-4：fusion 模式（低 df 关键词召回 + 融合打分，成员三）。

三条底线，与 M3-1 一致：
1. fusion 不能绕过授权、不能绕过版本范围（换排序 ≠ 换权限）
2. 抽词阶段的坏输入（纯标点、全是虚词）必须退化为 trgm，不能 500、不能返回空
3. 参数默认值就是选型文档给的起步值，HTTP 层不暴露调参入口

抽词是纯函数，单独测；检索行为走与 M3-1 相同的 conftest 夹具。
"""

import pytest

from app.repositories import indexing
from app.repositories.indexing import (
    FUSION_W1,
    FUSION_W2,
    _candidate_terms,
    _pick_terms,
)


def _search(client, tokens, ids, *, wid="wa", kid="kb_a", token="user_a", **body):
    return client.post(
        f"/workspaces/{ids[wid]}/knowledge-bases/{ids[kid]}/search",
        headers={"Authorization": tokens[token]},
        json=body,
    )


# ---------------------------------------------------------------- 抽词（纯函数）


def test_candidate_terms_covers_query_words():
    terms = _candidate_terms("公司的注册资本是多少")
    assert "注册资本" in terms
    # 2–4 字都要有，否则抽词粒度不足以命中不同长度的词
    assert "注册" in terms
    assert len(max(terms, key=len)) == 4


def test_candidate_terms_never_cross_punctuation():
    """跨标点拼出的"本多"在原文里 df=0，但它本来就不该出现在候选集里。"""
    terms = _candidate_terms("注册资本，是多少")
    assert "本多" not in terms
    assert "注册资本" in terms


def test_candidate_terms_is_deduped_and_ordered():
    terms = _candidate_terms("婚假多少天")
    assert len(terms) == len(set(terms))
    assert terms[0] == "婚假"  # 保持出现顺序，"婚假"是最先出现的 2 字串


def test_pick_terms_keeps_only_the_longest_of_substrings():
    scored = [("注册资本", 2), ("注册", 2), ("资本", 2), ("册资", 2), ("员工手册", 3)]
    assert _pick_terms(scored, top_terms=5) == ["注册资本", "员工手册"]


def test_pick_terms_respects_top_k():
    scored = [("春节", 1), ("婚假", 2), ("丧假", 3), ("产假", 4)]
    assert _pick_terms(scored, top_terms=2) == ["春节", "婚假"]


def test_fusion_weights_sum_to_one():
    """融合分必须落在 [0,1]，否则 min_score 的区间约束就失去意义。"""
    assert abs(FUSION_W1 + FUSION_W2 - 1.0) < 1e-9


# ---------------------------------------------------------------- 检索行为


def test_fusion_mode_returns_descending_scores(client, tokens, ids):
    r = _search(client, tokens, ids, query="住宿报销上限多少", mode="fusion")
    assert r.status_code == 200, f"{r.request.url} -> {r.text}"
    items = r.json()["items"]
    assert items, "fusion 应命中 A_TEXT（含“住宿报销上限为每天 500 元”）"
    scores = [i["score"] for i in items]
    assert all(isinstance(s, float) for s in scores)
    assert scores == sorted(scores, reverse=True)
    assert all(0.0 <= s <= 1.0 for s in scores)


def test_fusion_does_not_degrade_to_keyword_substring_match(client, tokens, ids):
    """整句不会原样出现在正文里，keyword 检索不到；fusion 靠关键词召回拿到它。"""
    query = "普通员工一线城市出差住宿报销上限是多少"
    keyword = _search(client, tokens, ids, query=query).json()["items"]
    fusion = _search(client, tokens, ids, query=query, mode="fusion").json()["items"]
    assert keyword == []
    assert fusion


def test_fusion_falls_back_instead_of_failing_on_junk_query(client, tokens, ids):
    """纯标点抽不出候选词，应退化为纯 trgm：结果与 trgm 模式逐条一致，且不 500。"""
    fusion = _search(client, tokens, ids, query="？？！", mode="fusion")
    trgm = _search(client, tokens, ids, query="？？！", mode="trgm")
    assert fusion.status_code == 200
    assert [i["chunk_id"] for i in fusion.json()["items"]] == [
        i["chunk_id"] for i in trgm.json()["items"]
    ]


def test_fusion_cannot_bypass_authorization(client, tokens, ids):
    """A 的凭证 + fusion 请求 B 的 kb：仍要拒绝，且不泄露 B 的正文。"""
    r = _search(
        client,
        tokens,
        ids,
        wid="wb",
        kid="kb_b",
        token="user_a",
        query="保密制度",
        mode="fusion",
    )
    assert r.status_code in (403, 404)
    assert ids["secret_marker"] not in r.text


def test_fusion_respects_version_scope(client, tokens, ids):
    """已删除文档的片段即使字面更匹配，也不能被 fusion 的关键词召回捞出来。"""
    r = _search(
        client,
        tokens,
        ids,
        wid="wb",
        kid="kb_b",
        token="user_b",
        query="B工作区保密制度正文",
        mode="fusion",
    )
    assert r.status_code == 200
    chunk_ids = [i["chunk_id"] for i in r.json()["items"]]
    assert ids["chunk_b"] in chunk_ids
    assert ids["deleted_citation"] not in chunk_ids


# ---------------------------------------------------------------- df 快路径（M3-4）


def test_fusion_df_switch_selects_expected_sql(monkeypatch):
    """开关只切换 SQL 常量，不做别的分支——保证现场切换时行为可预期。"""
    monkeypatch.setattr(indexing, "FUSION_DF_FASTPATH", True)
    assert indexing._fusion_df_sql() is indexing._FUSION_DF_SQL_FAST
    monkeypatch.setattr(indexing, "FUSION_DF_FASTPATH", False)
    assert indexing._fusion_df_sql() is indexing._FUSION_DF_SQL


@pytest.mark.parametrize(
    "query",
    [
        "住宿报销上限多少",          # 纯中文，候选词少
        "在同一单位连续干满十年的员工续签合同时可以要求签订哪种类型的劳动合同",  # 长问句，候选词最多
        "婚假多少天",                # 3 字短问句，候选词极少
        "公司注册资本是多少？",      # 含标点与"注册资本"这类低 df 词
    ],
)
def test_fusion_df_fastpath_returns_identical_results(client, tokens, ids, monkeypatch, query):
    """快路径与原 ILIKE 实现必须返回逐字段相同的结果。

    strpos(lower(a), lower(b)) > 0 与 a ILIKE '%'||b||'%' 在语义上等价，
    前提是 b 里不含 ILIKE 元字符（% 和 _ 已被 _TERM_SPLIT_RE 切掉）。
    如果这条红了，说明某个中文/标点边界上两者不等价——必须先修正确性，
    不能当成"优化的正常波动"。
    """
    monkeypatch.setattr(indexing, "FUSION_DF_FASTPATH", True)
    fast = _search(client, tokens, ids, query=query, mode="fusion").json()["items"]
    monkeypatch.setattr(indexing, "FUSION_DF_FASTPATH", False)
    slow = _search(client, tokens, ids, query=query, mode="fusion").json()["items"]

    assert [(i["chunk_id"], i["score"]) for i in fast] == [
        (i["chunk_id"], i["score"]) for i in slow
    ]
