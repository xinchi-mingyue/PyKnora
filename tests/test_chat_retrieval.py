"""问答链路的检索接线（M3-1）：模式透传 + score 透传（成员四）。

为什么单独一个文件：
- `evidence.gate()` 的 `LOW_SCORE` 分支只有在 hit 里带 `score` 时才会生效；
  如果 `chat._retrieve()` 忘了把 `chunk.score` 塞进去，门控会静默失效。
- 检索模式（keyword/trgm/fusion）必须由配置决定，且非法值要能安全回退。

这些用例不需要数据库：把 `indexing` 的三个函数换成桩即可。
"""

from app.models.entities import IndexedChunk
from app.services import chat


def _chunk(score: float | None) -> IndexedChunk:
    return IndexedChunk(
        "chunk-1",
        "gen-1",
        "ver-1",
        1,
        "员工出差住宿上限为每晚 600 元。",
        '{"char_start": 0, "char_end": 16}',
        score,
    )


def _patch_indexing(monkeypatch, chunk: IndexedChunk, captured: dict) -> None:
    monkeypatch.setattr(
        chat.indexing,
        "get_searchable_scope",
        lambda conn, kid: {
            "workspace_id": "ws-1",
            "active_generation_id": "gen-1",
            "kb_deleted_at": None,
        },
    )
    monkeypatch.setattr(
        chat.indexing,
        "list_searchable_documents",
        lambda conn, kid: [("doc-1", "ver-1", "差旅报销制度")],
    )

    def fake_search(conn, generation_id, version_ids, query, top_k, **kwargs):
        captured["mode"] = kwargs.get("mode")
        captured["top_k"] = top_k
        return [chunk]

    monkeypatch.setattr(chat.indexing, "search_chunks", fake_search)


def test_retrieval_mode_defaults_to_keyword(monkeypatch):
    monkeypatch.delenv("CHAT_RETRIEVAL_MODE", raising=False)
    assert chat.retrieval_mode() == "keyword"


def test_retrieval_mode_reads_env_and_falls_back(monkeypatch):
    monkeypatch.setenv("CHAT_RETRIEVAL_MODE", "fusion")
    assert chat.retrieval_mode() == "fusion"
    monkeypatch.setenv("CHAT_RETRIEVAL_MODE", "not-a-mode")
    assert chat.retrieval_mode() == "keyword"


def test_retrieve_passes_mode_and_score(monkeypatch):
    """fusion 模式下：mode 透传给 SQL，chunk.score 进 hit，门控才可能看到分数。"""
    captured: dict = {}
    _patch_indexing(monkeypatch, _chunk(0.42), captured)

    hits = chat._retrieve(None, ["kb-1"], "住宿上限是多少元？", mode="fusion")

    assert captured["mode"] == "fusion"
    assert captured["top_k"] == 5
    assert len(hits) == 1
    assert hits[0]["score"] == 0.42
    assert hits[0]["document_name"] == "差旅报销制度"


def test_retrieve_keyword_mode_keeps_score_none(monkeypatch):
    """keyword 模式没有分数：hit 里是 None，门控据此跳过阈值判断。"""
    captured: dict = {}
    _patch_indexing(monkeypatch, _chunk(None), captured)

    hits = chat._retrieve(None, ["kb-1"], "住宿上限是多少元？", mode="keyword")

    assert captured["mode"] == "keyword"
    assert hits[0]["score"] is None
