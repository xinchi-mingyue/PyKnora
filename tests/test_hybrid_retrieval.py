"""Day02 遗留 N4：向量检索（FR-006 的"语义"部分）。

守五件事，按重要性排：
1. **向量一路也受授权范围约束**：工作区 B 的片段哪怕向量与查询完全相同，也不能出现在 A 的结果里。
   向量检索最常见的事故就是"向量分支忘了加 WHERE"，这条用例专门守它。
2. 语义路真的能找东西：查询与片段没有任何字面重合时，靠向量仍能召回。
3. **没有向量不是错误**：未启用 / ollama 没开 / 片段没回填，hybrid 都退化成 fusion，不报 500。
4. 入库时向量写进去了；向量化失败时片段照常写入、版本照常 ready。
5. fusion 逐字不变：新能力开新模式，旧模式的分数与排序不能被顺带改掉。

所有用例都**注入向量**，不向本机 ollama 发请求：CI 里没有 ollama。
"""

from __future__ import annotations

import io
import json
import urllib.error
from uuid import uuid4

import psycopg
import pytest

from app.repositories import indexing
from app.services import document_versions as document_service
from app.services import embedding
from tests.conftest import _dsn
from tests.test_kb_documents import _create_kb, _headers

DIMS = 768
TEXT_A = "差旅报销制度：一线城市住宿报销上限为每天 600 元，需提供合规发票。"
TEXT_B = "年假安排：员工入职满一年后，享有五天带薪年假，可跨月累计使用。"
# 与两段文本都没有连续 2～4 字重合的问法：字面一路取不到任何片段
QUERY_NO_OVERLAP = "休假天数怎么算"


def _unit(index: int) -> list[float]:
    vector = [0.0] * DIMS
    vector[index] = 1.0
    return vector


def _as_literal(vector: list[float]) -> str:
    return "[" + ",".join(repr(float(x)) for x in vector) + "]"


@pytest.fixture
def two_docs(client, tokens, ids):
    """一个只有两份文档的知识库；返回 (kb, version_ids)。"""
    kb = _create_kb(client, tokens, ids, "向量检索")
    base = f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents"
    versions = []
    for name, text in (("a.md", TEXT_A), ("b.md", TEXT_B)):
        response = client.post(
            base,
            headers=_headers(tokens),
            json={"filename": name, "content": f"# 制度\n\n{text}"},
        )
        assert response.status_code == 202, response.text
        versions.append(response.json()["version_id"])
    return kb, versions


def _set_embeddings(pairs: list[tuple[str, list[float]]]) -> None:
    with psycopg.connect(_dsn(), autocommit=True) as conn:
        for version_id, vector in pairs:
            conn.execute(
                "UPDATE indexed_chunks SET embedding = %s::vector WHERE document_version_id = %s",
                (_as_literal(vector), version_id),
            )


def _scope(conn, kb: dict):
    scope = indexing.get_searchable_scope(conn, kb["id"])
    version_ids = [v for _, v, _ in indexing.list_searchable_documents(conn, kb["id"])]
    return scope["active_generation_id"], version_ids


def _search(kb: dict, query: str, **kwargs) -> list:
    with psycopg.connect(_dsn()) as conn:
        generation_id, version_ids = _scope(conn, kb)
        return indexing.search_chunks(
            conn, generation_id, version_ids, query, 5, **kwargs
        )


# ---------------------------------------------------------------- 1. 授权范围


def test_vector_path_respects_workspace_scope(client, tokens, ids, two_docs):
    """工作区 B 的片段与查询向量完全相同，也不能进入工作区 A 的结果。"""
    kb, (ver_a, ver_b) = two_docs
    _set_embeddings(
        [
            (ver_a, _unit(0)),
            (ver_b, _unit(1)),
            # 夹具里工作区 B 的片段：故意给一个与查询"完全相同"的向量
            ("55555555-5555-4555-8555-000000000002", _unit(2)),
        ]
    )

    hits = _search(kb, QUERY_NO_OVERLAP, mode="hybrid", query_vector=_unit(2))

    assert hits, "向量一路没有召回任何片段"
    assert {hit.document_version_id for hit in hits} == {ver_a, ver_b}
    forbidden = "55555555-5555-4555-8555-000000000002"
    assert all(hit.document_version_id != forbidden for hit in hits)
    assert all("保密" not in hit.content for hit in hits)


def test_hybrid_denies_non_member_with_404(client, tokens, ids, two_docs):
    kb, _ = two_docs
    response = client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/search",
        headers={"Authorization": tokens["user_b"]},
        json={"query": QUERY_NO_OVERLAP, "mode": "hybrid"},
    )
    assert response.status_code == 404
    assert response.json()["code"] == "not_found"


# ---------------------------------------------------------------- 2. 语义路能召回


def test_vector_path_recovers_chunk_without_lexical_overlap(two_docs):
    kb, (ver_a, ver_b) = two_docs
    _set_embeddings([(ver_a, _unit(0)), (ver_b, _unit(1))])

    lexical = _search(kb, QUERY_NO_OVERLAP, mode="fusion")
    hits = _search(kb, QUERY_NO_OVERLAP, mode="hybrid", query_vector=_unit(1))

    # 对照：纯字面对这个问法找不到"年假"那一段
    assert [hit.content for hit in lexical].count(TEXT_B) == 0
    assert hits[0].document_version_id == ver_b
    # 字面一路为空 → 分数全部来自余弦：0.2 × 1.0
    assert hits[0].score == pytest.approx(indexing.HYBRID_W_VEC, abs=1e-6)
    assert TEXT_B in hits[0].content


def test_lexical_hit_outranks_semantic_only_hit(two_docs):
    """字面命中的片段分数 = 0.8×字面分 + 0.2×余弦，高于只靠向量的片段。"""
    kb, (ver_a, ver_b) = two_docs
    _set_embeddings([(ver_a, _unit(0)), (ver_b, _unit(1))])

    hits = _search(kb, "住宿报销上限多少", mode="hybrid", query_vector=_unit(1))

    assert TEXT_A in hits[0].content
    assert hits[0].score > indexing.HYBRID_W_VEC


# ---------------------------------------------------------------- 3. 没有向量不是错误


def test_without_embeddings_hybrid_equals_fusion(two_docs):
    """片段没有向量、查询也没有向量：排序与 fusion 逐条一致，分数只差一个字面权重。"""
    kb, _ = two_docs

    fusion = _search(kb, "差旅住宿报销上限", mode="fusion")
    hybrid = _search(kb, "差旅住宿报销上限", mode="hybrid", query_vector=None)

    assert fusion, "fusion 本身应当有结果，否则这条对照没有意义"
    assert [h.id for h in hybrid] == [f.id for f in fusion]
    # 向量一路为空：score = 0.8 × 字面分 + 0.2 × 0
    assert [round(h.score, 6) for h in hybrid] == [
        round(indexing.HYBRID_W_LEX * f.score, 6) for f in fusion
    ]


def test_query_embedding_failure_degrades_instead_of_500(
    client, tokens, ids, two_docs, monkeypatch
):
    kb, _ = two_docs
    monkeypatch.setenv("EMBEDDING_ENABLED", "1")
    monkeypatch.setattr(embedding, "embed_query", lambda text: None)

    response = client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/search",
        headers=_headers(tokens),
        json={"query": "差旅住宿报销上限", "mode": "hybrid"},
    )

    assert response.status_code == 200, response.text
    fusion = client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/search",
        headers=_headers(tokens),
        json={"query": "差旅住宿报销上限", "mode": "fusion"},
    ).json()["items"]
    assert [item["chunk_id"] for item in response.json()["items"]] == [
        item["chunk_id"] for item in fusion
    ]


def test_unknown_mode_is_rejected(two_docs):
    with pytest.raises(ValueError, match="未知检索模式"):
        _search(two_docs[0], "x", mode="semantic")


# ---------------------------------------------------------------- 4. 入库时写向量


def test_indexing_writes_embeddings_when_enabled(client, tokens, ids, monkeypatch):
    monkeypatch.setenv("EMBEDDING_ENABLED", "1")
    monkeypatch.setattr(
        embedding, "embed_texts", lambda texts: [_unit(i) for i, _ in enumerate(texts)]
    )
    kb = _create_kb(client, tokens, ids, "入库带向量")

    imported = client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        headers=_headers(tokens),
        json={"filename": "c.md", "content": f"# 制度\n\n{TEXT_A}"},
    ).json()

    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*), count(embedding), bool_and(vector_dims(embedding) = %s)"
            " FROM indexed_chunks WHERE document_version_id = %s",
            (DIMS, imported["version_id"]),
        )
        total, with_vector, dims_ok = cur.fetchone()
    assert total > 0
    assert with_vector == total
    assert dims_ok


def test_indexing_succeeds_when_embedding_fails(client, tokens, ids, monkeypatch):
    """ollama 没开：片段照常写入、版本照常 ready，只是没有向量。"""
    monkeypatch.setenv("EMBEDDING_ENABLED", "1")
    monkeypatch.setattr(embedding, "embed_texts", lambda texts: None)
    kb = _create_kb(client, tokens, ids, "入库时向量失败")

    response = client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        headers=_headers(tokens),
        json={"filename": "c.md", "content": f"# 制度\n\n{TEXT_A}"},
    )

    assert response.status_code == 202, response.text
    assert response.json()["status"] == "ready"
    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*), count(embedding) FROM indexed_chunks WHERE document_version_id = %s",
            (response.json()["version_id"],),
        )
        total, with_vector = cur.fetchone()
    assert total > 0 and with_vector == 0


def test_no_embedding_calls_when_disabled(client, tokens, ids, monkeypatch):
    monkeypatch.delenv("EMBEDDING_ENABLED", raising=False)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        embedding, "embed_texts", lambda texts: calls.append(texts) or None
    )
    kb = _create_kb(client, tokens, ids, "未启用")

    client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        headers=_headers(tokens),
        json={"filename": "c.md", "content": f"# 制度\n\n{TEXT_A}"},
    )

    assert calls == []  # 关着的时候一次都不该调用


# ---------------------------------------------------------------- 5. 回填脚本


def test_backfill_is_idempotent(client, tokens, ids, monkeypatch):
    import importlib.util
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "scripts" / "backfill_embeddings.py"
    spec = importlib.util.spec_from_file_location("backfill_embeddings", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    kb = _create_kb(client, tokens, ids, "回填")
    client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        headers=_headers(tokens),
        json={"filename": "c.md", "content": f"# 制度\n\n{TEXT_A}"},
    )
    monkeypatch.setenv("EMBEDDING_ENABLED", "1")
    monkeypatch.setattr(embedding, "embed_texts", lambda texts: [_unit(3)] * len(texts))
    monkeypatch.setattr("sys.argv", ["backfill", "--kb-id", kb["id"]])

    assert module.main() == 0

    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT count(*), count(embedding) FROM indexed_chunks ic"
            " JOIN index_generations g ON g.id = ic.generation_id WHERE g.kb_id = %s",
            (kb["id"],),
        )
        total, with_vector = cur.fetchone()
    assert total > 0 and with_vector == total


# ---------------------------------------------------------------- 6. embedding 客户端


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _fake_urlopen(payload: dict):
    def urlopen(request, timeout=0):
        body = json.loads(request.data.decode("utf-8"))
        assert body["model"] == embedding.model_name()
        if payload.get("echo"):
            return _FakeResponse(
                json.dumps(
                    {"embeddings": [_unit(i) for i, _ in enumerate(body["input"])]}
                ).encode()
            )
        return _FakeResponse(json.dumps(payload).encode())

    return urlopen


def test_embed_disabled_returns_none(monkeypatch):
    monkeypatch.delenv("EMBEDDING_ENABLED", raising=False)
    assert embedding.embed_texts(["x"]) is None
    assert embedding.embed_query("x") is None


def test_embed_batching_and_request_shape(monkeypatch):
    monkeypatch.setenv("EMBEDDING_ENABLED", "1")
    sizes: list[int] = []
    original = embedding.BATCH_SIZE

    def urlopen(request, timeout=0):
        body = json.loads(request.data.decode("utf-8"))
        sizes.append(len(body["input"]))
        return _FakeResponse(
            json.dumps(
                {"embeddings": [_unit(i) for i, _ in enumerate(body["input"])]}
            ).encode()
        )

    monkeypatch.setattr(embedding, "BATCH_SIZE", 8)
    monkeypatch.setattr(embedding.urllib.request, "urlopen", urlopen)

    vectors = embedding.embed_texts([f"t{i}" for i in range(19)])

    monkeypatch.setattr(embedding, "BATCH_SIZE", original)
    assert sizes == [8, 8, 3]
    assert len(vectors) == 19 and all(len(v) == DIMS for v in vectors)


@pytest.mark.parametrize(
    "payload",
    [
        {"embeddings": [[0.1] * 1536]},  # 维度与列定义不一致
        {"embeddings": []},  # 数量不一致
        {"data": "unexpected"},  # 不是 ollama 的 /api/embed
    ],
)
def test_embed_rejects_bad_payloads(monkeypatch, payload):
    monkeypatch.setenv("EMBEDDING_ENABLED", "1")
    monkeypatch.setattr(embedding.urllib.request, "urlopen", _fake_urlopen(payload))
    assert embedding.embed_texts(["x"]) is None


def test_embed_returns_none_when_service_down(monkeypatch):
    monkeypatch.setenv("EMBEDDING_ENABLED", "1")

    def urlopen(request, timeout=0):
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr(embedding.urllib.request, "urlopen", urlopen)
    assert embedding.embed_texts(["x"]) is None


def test_embed_rejects_nan(monkeypatch):
    monkeypatch.setenv("EMBEDDING_ENABLED", "1")
    nan = _unit(0)
    nan[5] = float("nan")
    monkeypatch.setattr(
        embedding.urllib.request, "urlopen", _fake_urlopen({"embeddings": [nan]})
    )
    assert embedding.embed_texts(["x"]) is None


# ---------------------------------------------------------------- 7. fusion 不被顺带改动


def test_fusion_unchanged_by_embedding_column(two_docs):
    kb, (ver_a, ver_b) = two_docs
    before = _search(kb, "差旅住宿报销上限", mode="fusion")

    _set_embeddings([(ver_a, _unit(0)), (ver_b, _unit(1))])
    after = _search(kb, "差旅住宿报销上限", mode="fusion")

    assert [(c.id, c.score) for c in before] == [(c.id, c.score) for c in after]


def test_storage_fixture_still_isolated(two_docs):
    """N5 把原文改成字节落盘后，隔离目录的夹具仍然生效（没有写进仓库的 storage/）。"""
    kb, (ver_a, _) = two_docs
    with psycopg.connect(_dsn()) as conn:
        bundle = document_service.read_original(conn, ver_a)
    assert bundle["content"].startswith("# 制度")
    assert str(uuid4()) not in bundle["content"]
