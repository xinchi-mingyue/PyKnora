"""M3-5：性能与质量回归（契约 PERF-01 / REG-01 / REG-02）。

四条，对应执行计划 M3-5 的四个检查点，但各自换了断言对象，避免与既有用例
在同一件事上重复断言（改一处、两边红）：

1. **评测无退化**（PERF-01）：候选三轮 vs 基线三轮，逐题 hit 与 top-5 片段序列
   完全一致。数据级检查，读 `eval/results/*.json`，不需要起库。
   为什么这是硬断言而不是"看数字差不多"：基线三轮互差 0 道题，所以任何一处
   差异都只能归因于优化本身，没有噪声可以推给环境。

2. **引用链路未被优化破坏**（PERF-01）：检索返回的每条片段都能按 `chunk_id`
   打开，且返回正文与 `snippet` 逐字相同 —— 这是 `quote_hash` 的生成基础。
   `quote_hash` 本身是否等于 SHA-256、撤权后是否 404，由
   `test_citation_reauth.py` 覆盖，本文件不重复。

3. **缓存安全**（REG-02）：当前未引入检索缓存，本项"不适用"。这里把
   "不适用"写成可执行断言 —— 一旦有人给检索路径加 `@lru_cache`，这条会红，
   提示必须先补齐 REG-02 的四条验收（key 含授权后的 version_ids/generation_id、
   跨区不复用、撤权后 miss、命中路径仍做引用二次授权）。

4. **越权与范围**（PERF-01）：`test_deny.py` 已在 HTTP 层断言跨工作区 404，
   不重复。这里测更下层、也是这次优化真正动过的地方：df 抽词与主查询是否仍按
   `generation_id` + `document_version_id` 双重过滤。换了排序/快路径 ≠ 换了权限。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import psycopg

from app.repositories import indexing
from app.services import chat as chat_service

ROOT = Path(__file__).resolve().parent.parent
RESULTS = ROOT / "eval" / "results"

BASELINE = "day04_baseline"
CANDIDATE = "day04_candidate"


# ---------------------------------------------------------------- 夹具辅助


def _dsn() -> str:
    """与 conftest 同口径：优先环境变量，其次项目根目录 .env。"""
    import os

    dsn = os.environ.get("DATABASE_URL")
    if dsn:
        return dsn
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip()
    raise RuntimeError("未找到 DATABASE_URL")


def _load_rounds(prefix: str) -> list[dict]:
    """读三轮结果文件；缺文件直接失败 —— 这三份是入库的交付物，丢了本身就是回归。"""
    out = []
    for n in (1, 2, 3):
        path = RESULTS / f"{prefix}_r{n}.json"
        assert path.exists(), f"缺少基线结果文件 {path}"
        out.append(json.loads(path.read_text(encoding="utf-8")))
    return out


def _shape(run: dict) -> dict[str, tuple[bool, tuple[str, ...]]]:
    """每题 → (是否命中, top-5 片段序列)。序列而不是集合：排序变了也算退化。"""
    return {
        c["id"]: (c["hit"], tuple(r["chunk_id"] for r in c["retrieved"]))
        for c in run["cases"]
    }


def _summary(run: dict) -> tuple[float, float, int]:
    s = run["summary"]
    return (s["recall_at_5"], s["precision_at_5"], s["deny_pass"])


def _search(
    client, tokens, ids, query: str, *, mode: str = "fusion", token: str = "user_a"
):
    return client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{ids['kb_a']}/search",
        headers={"Authorization": tokens[token]},
        json={"query": query, "mode": mode, "top_k": 5},
    )


def _scope(conn, kb_id: str) -> tuple[str, list[str]]:
    """还原检索路径取的代次与版本范围，不硬编码 UUID（seed 一换就失效）。"""
    with conn.cursor() as cur:
        cur.execute(
            "SELECT active_generation_id::text FROM knowledge_bases WHERE id = %s",
            (kb_id,),
        )
        row = cur.fetchone()
        assert row and row[0], f"知识库 {kb_id} 没有 active generation"
        cur.execute(
            """
            SELECT current_version_id::text FROM documents
             WHERE kb_id = %s AND deleted_at IS NULL AND current_version_id IS NOT NULL
            """,
            (kb_id,),
        )
        return row[0], [r[0] for r in cur.fetchall()]


def _df_rows(
    conn, sql: str, generation_id: str, version_ids: list[str], terms: list[str]
):
    """跑一版 df 抽词 SQL，返回 {(term, df, total)}。"""
    with conn.cursor() as cur:
        cur.execute(
            sql,
            {
                "generation_id": generation_id,
                "version_ids": version_ids,
                "terms": terms,
            },
        )
        return {(r[0], r[1], r[2]) for r in cur.fetchall()}


# ---------------------------------------------------------------- 1. 评测无退化


def test_recall_not_regressed_against_frozen_baseline():
    """候选三轮必须与基线三轮逐题同形：hit 相同、top-5 序列相同、summary 相同。"""
    baseline = _load_rounds(BASELINE)
    candidate = _load_rounds(CANDIDATE)

    # 先证明基线自己是可复现的，否则"跟基线比"没有意义
    for i in (1, 2):
        assert _shape(baseline[0]) == _shape(baseline[i]), (
            f"基线 r1 与 r{i + 1} 不一致，基线本身不稳定"
        )

    base, cand = _shape(baseline[0]), _shape(candidate[0])
    assert base.keys() == cand.keys(), "题目集合变了，不能与冻结基线对比"

    regressed = [qid for qid in base if base[qid][0] and not cand[qid][0]]
    assert not regressed, f"命中退化的题：{regressed}"
    assert {qid for qid, v in base.items() if v[0]} == {
        qid for qid, v in cand.items() if v[0]
    }

    reordered = [qid for qid in base if base[qid][1] != cand[qid][1]]
    assert not reordered, f"top-5 片段序列变化的题：{reordered}"

    assert _summary(baseline[0]) == _summary(candidate[0]) == _summary(candidate[2])


def test_candidate_rounds_are_reproducible():
    """候选三轮必须自己一致 —— M3-1 冻结的意义就在这里，跑三遍得三个数等于没冻。"""
    candidate = _load_rounds(CANDIDATE)
    for i in (1, 2):
        assert _shape(candidate[0]) == _shape(candidate[i]), (
            f"候选 r1 与 r{i + 1} 不一致"
        )


# ---------------------------------------------------------------- 2. 引用链路


def test_search_hits_can_be_opened_as_citations(client, tokens, ids):
    """检索返回的片段必须都能按 chunk_id 打开，且正文与 snippet 逐字相同。

    这是 quote_hash 的生成基础：哈希是对 `indexed_chunks.content` 算的，
    一旦检索返回的 snippet 与引用接口读到的正文不是同一份，哈希校验就会假失败。
    """
    found = _search(client, tokens, ids, "住宿报销上限")
    assert found.status_code == 200, found.text
    items = found.json()["items"]
    assert items, "夹具里的差旅片段应当能命中"

    for item in items:
        opened = client.get(
            f"/citations/{item['chunk_id']}",
            headers={"Authorization": tokens["user_a"]},
        )
        assert opened.status_code == 200, f"引用打不开：{opened.text}"
        assert opened.json()["content"] == item["snippet"]


# ---------------------------------------------------------------- 3. 缓存安全


_CACHE_DECORATOR = re.compile(
    r"^\s*@(?:functools\.)?(?:lru_cache|cache)\b", re.MULTILINE
)


def test_no_cross_request_cache_in_retrieval_path():
    """REG-02 前置守卫：检索路径当前不得有跨请求缓存。

    报告里"缓存泄露：不适用"这句话必须可验证。这里检查两件事：
    1. 关键函数没有被 lru_cache 包装（运行时特征：有 cache_info / cache_clear）
    2. 两个模块的源码里没有缓存装饰器

    一旦这条红了，说明有人给检索或会话路径加了缓存 —— 那么在合入前必须补
    REG-02 的四条验收，不能只把这条测试删掉。
    """
    import inspect

    guarded = (
        indexing.search_chunks,
        indexing._fusion_terms,
        chat_service._retrieve,
    )
    wrapped = [f.__qualname__ for f in guarded if hasattr(f, "cache_clear")]
    assert not wrapped, (
        f"这些函数被缓存包装了：{wrapped}。引入检索缓存后必须补 REG-02："
        "key 含授权后的 version_ids/generation_id、跨工作区不复用、"
        "撤权/删除/版本切换后必须 miss、命中路径仍做引用二次授权。"
    )

    for module in (indexing, chat_service):
        assert not _CACHE_DECORATOR.search(inspect.getsource(module)), (
            f"{module.__name__} 里出现了缓存装饰器，需先补齐 REG-02 再合入"
        )


# ---------------------------------------------------------------- 4. 越权与范围


def test_df_terms_still_scope_by_generation_and_version(ids):
    """df 抽词换写法之后，范围过滤不能松：代次不同 → 看不到；版本为空 → 查不到。"""
    with psycopg.connect(_dsn(), autocommit=True) as conn:
        gen_a, ver_a = _scope(conn, ids["kb_a"])
        gen_b, ver_b = _scope(conn, ids["kb_b"])
        probe = ["住宿"]  # 只出现在 A 的差旅片段里

        fast_a = _df_rows(conn, indexing._FUSION_DF_SQL_FAST, gen_a, ver_a, probe)
        assert any(df >= 1 for _, df, _ in fast_a), "A 的代次里应当能数到「住宿」"

        # 同代次、但换到 B 的版本范围 → 数不到（范围生效）
        fast_b = _df_rows(conn, indexing._FUSION_DF_SQL_FAST, gen_b, ver_b, probe)
        assert all(df == 0 for _, df, _ in fast_b), (
            f"B 的范围里不应数到「住宿」：{fast_b}"
        )

        # 空版本范围 → 一行都不该返回（CROSS JOIN 空集）
        assert _df_rows(conn, indexing._FUSION_DF_SQL_FAST, gen_a, [], probe) == set()

        # 两版实现的范围行为必须相同
        for gen, vers in ((gen_a, ver_a), (gen_b, ver_b), (gen_a, [])):
            assert _df_rows(
                conn, indexing._FUSION_DF_SQL_FAST, gen, vers, probe
            ) == _df_rows(conn, indexing._FUSION_DF_SQL, gen, vers, probe), (
                "快慢两版在范围过滤上不一致"
            )


def test_search_never_returns_chunks_outside_version_scope(ids):
    """主查询同样必须按版本范围收敛：B 的代次里检索不到 A 的正文。"""
    with psycopg.connect(_dsn(), autocommit=True) as conn:
        gen_b, ver_b = _scope(conn, ids["kb_b"])
        for mode in ("fusion", "keyword", "trgm"):
            hits = indexing.search_chunks(
                conn, gen_b, ver_b, "住宿报销上限", 5, mode=mode
            )
            stray = [h.id for h in hits if str(h.id) in {ids["chunk_a"]}]
            assert not stray, f"{mode} 模式把 A 的片段带出来了：{stray}"
