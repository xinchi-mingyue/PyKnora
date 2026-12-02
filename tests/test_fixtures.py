"""夹具自检：确认 A/B 两个工作区的数据真的写进了数据库。

这条测试不验证业务功能，只验证 `ids` 夹具可用——
后续 AUTH-01～12 全部依赖它。
"""

from tests.conftest import ID, SECRET_MARKER


def test_ids_fixture_seeded(ids):
    """夹具应返回完整的一套 ID。"""
    required = [
        "wa",
        "wb",
        "kb_a",
        "kb_b",
        "doc_a",
        "doc_b",
        "doc_deleted",
        "chunk_a",
        "chunk_b",
        "citation_b",
        "deleted_citation",
    ]
    for key in required:
        assert ids.get(key), f"ids 缺少 {key}"

    # 契约 C3：citation_b 与 deleted_citation 不能是同一个
    assert ids["citation_b"] != ids["deleted_citation"]


def test_seed_data_is_queryable(ids):
    """数据确实落库：能查到工作区 B 的片段，且已删除文档带 deleted_at。"""
    import psycopg

    from tests.conftest import _dsn

    with psycopg.connect(_dsn()) as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT content FROM indexed_chunks WHERE id = %s",
                (ids["citation_b"],),
            )
            row = cur.fetchone()
            assert row is not None, "工作区 B 的片段没有写入"
            assert SECRET_MARKER in row[0]

            cur.execute(
                "SELECT deleted_at FROM documents WHERE id = %s",
                (ids["doc_deleted"],),
            )
            row = cur.fetchone()
            assert row is not None and row[0] is not None, "已删除文档缺少 deleted_at"

            cur.execute(
                "SELECT role FROM memberships WHERE user_id = %s AND workspace_id = %s",
                (ID["admin_a"], ids["wa"]),
            )
            assert cur.fetchone()[0] == "admin"
