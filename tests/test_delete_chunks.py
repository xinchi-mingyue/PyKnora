"""M3-11 / T3-18：删除清理 `delete_document_chunks`。

测的核心只有一句话：**删一份文档的片段，必须删光它在所有代次、所有版本里的片段。**

只删当前代次的后果是：回滚一次，被删的内容又回来了——那正是 AUTH-10 要防的
"删除后仍能检索到"。这条用 `test_deletes_across_all_generations` 钉住，
变异测试里把语句加上 `AND generation_id = <当前代次>` 必须让它变红。

数据的来路
==========
自建 workspace→kb→source→document→version，整段未提交，用例结束 rollback()。
不复用 conftest 的 doc_a / kb_a / gen_a —— 那套固定 UUID 被成员四的 AUTH 测试
依赖着。

前置条件：`docker compose up -d`。连不上时整组 skipped，不伪装成 passed。
"""

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import tuple_row

from app.services.index_migration import config_fingerprint, start_generation
from app.services.indexing import delete_document_chunks, index_version

ROOT = Path(__file__).resolve().parent.parent

CFG = {"max_chars": 400, "overlap": 50, "min_chars": 80}

DOC_A = (
    "# 差旅报销制度\n\n## 1. 适用范围\n\n员工出差住宿上限为每晚 500 元。\n\n"
    "## 2. 报销流程\n\n出差结束后十个工作日内提交报销单。\n"
)
DOC_B = "# 印章管理办法\n\n## 1. 用印申请\n\n用印需部门负责人审批，登记后用印。\n"


def _dsn() -> str:
    dsn = os.environ.get("DATABASE_URL")
    if dsn:
        return dsn
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip()
    raise RuntimeError("未找到 DATABASE_URL")


def _connect(**kwargs):
    try:
        return psycopg.connect(_dsn(), connect_timeout=3, **kwargs)
    except Exception as exc:  # 数据库没起：跳过而不是失败，但要在报告里看得见
        pytest.skip(f"数据库不可用，删除清理用例跳过：{type(exc).__name__}: {exc}")


@pytest.fixture
def conn():
    c = _connect()
    try:
        yield c
    finally:
        c.rollback()
        c.close()


# ---------------------------------------------------------------- 造数据
# ⚠️ 以下 helper 是【测试替身·扮演 2A】，只活在未提交事务里，禁止进 app/。


def _new_kb(conn, label: str) -> tuple[str, str]:
    """造 workspace + kb，返回 (workspace_id, kb_id)。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "INSERT INTO workspaces (name) VALUES (%s) RETURNING id::text",
            (f"t-m311-{label}-{uuid.uuid4().hex[:8]}",),
        )
        ws = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO knowledge_bases (workspace_id, name)"
            " VALUES (%s, %s) RETURNING id::text",
            (ws, f"kb-{label}"),
        )
        kb = cur.fetchone()[0]
    return ws, kb


def _new_doc(
    conn, ws: str, kb: str, label: str, *, current: bool = True
) -> tuple[str, str]:
    """造 source + document + v1，返回 (document_id, version_id)。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "INSERT INTO sources (workspace_id, source_type, source_locator)"
            " VALUES (%s, 'upload', %s) RETURNING id::text",
            (ws, f"loc-{label}"),
        )
        src = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO documents (workspace_id, kb_id, logical_name)"
            " VALUES (%s, %s, %s) RETURNING id::text",
            (ws, kb, f"doc-{label}"),
        )
        doc = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO document_versions"
            " (document_id, source_id, content_sha256, version_no, parse_status)"
            " VALUES (%s, %s, %s, 1, 'ready') RETURNING id::text",
            (doc, src, uuid.uuid4().hex + uuid.uuid4().hex),
        )
        ver = cur.fetchone()[0]
        if current:
            cur.execute(
                "UPDATE documents SET current_version_id = %s WHERE id = %s", (ver, doc)
            )
    return doc, ver


def _new_version(conn, doc: str, label: str, *, version_no: int) -> str:
    """给同一份文档加一个版本，用来验证"多版本全删"。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT source_id::text FROM document_versions"
            " WHERE document_id = %s ORDER BY version_no LIMIT 1",
            (doc,),
        )
        src = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO document_versions"
            " (document_id, source_id, content_sha256, version_no, parse_status)"
            " VALUES (%s, %s, %s, %s, 'ready') RETURNING id::text",
            (doc, src, uuid.uuid4().hex + uuid.uuid4().hex, version_no),
        )
        return cur.fetchone()[0]


def _new_generation(conn, kb: str, status: str = "building") -> str:
    gen = start_generation(conn, kb, config_fingerprint(CFG))
    _set_status(conn, gen, status)
    return gen


def _set_status(conn, gen: str, status: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE index_generations SET status = %s WHERE id = %s", (status, gen)
        )


def _set_pointer(conn, kb: str, gen: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE knowledge_bases SET active_generation_id = %s WHERE id = %s",
            (gen, kb),
        )


def _soft_delete(conn, doc: str) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE documents SET deleted_at = now() WHERE id = %s", (doc,))


def _count_chunks(conn, gen: str) -> int:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks WHERE generation_id = %s", (gen,)
        )
        return cur.fetchone()[0]


def _count_for_version(conn, ver: str) -> int:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks WHERE document_version_id = %s", (ver,)
        )
        return cur.fetchone()[0]


def _write_chunks(conn, gen: str, ver: str, text: str) -> int:
    return index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=text,
        filename="",
        cfg=CFG,
    )


# ==============================================================================
# 一、删得干净：所有代次、所有版本
# ==============================================================================


def test_deletes_across_all_generations(conn):
    """G1 和 G2 都写了同一份文档的片段，删一次必须两边都归零。

    只删当前代次的话，回滚一次内容就回来了——AUTH-10 的核心。
    """
    ws, kb = _new_kb(conn, "allgen")
    doc, ver = _new_doc(conn, ws, kb, "allgen")
    g1 = _new_generation(conn, kb, "retired")
    g2 = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, g2)
    n1 = _write_chunks(conn, g1, ver, DOC_A)
    n2 = _write_chunks(conn, g2, ver, DOC_A)
    assert n1 > 0 and n2 > 0

    deleted = delete_document_chunks(conn, doc)

    assert deleted == n1 + n2, "返回值该是两代之和，不是只算当前代次"
    assert _count_chunks(conn, g1) == 0
    assert _count_chunks(conn, g2) == 0


def test_deletes_all_versions_of_document(conn):
    """v1 和 v2 都在索引里，删文档要把两个版本的片段一起删。"""
    ws, kb = _new_kb(conn, "allver")
    doc, ver1 = _new_doc(conn, ws, kb, "allver")
    ver2 = _new_version(conn, doc, "allver", version_no=2)
    gen = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, gen)
    n1 = _write_chunks(conn, gen, ver1, DOC_A)
    n2 = _write_chunks(conn, gen, ver2, DOC_B)
    assert n1 > 0 and n2 > 0

    assert delete_document_chunks(conn, doc) == n1 + n2

    assert _count_for_version(conn, ver1) == 0
    assert _count_for_version(conn, ver2) == 0


def test_soft_deleted_document_still_gets_cleaned(conn):
    """软删（deleted_at 非空）正是要清片段的场景，不能被"只看未删除"挡掉。"""
    ws, kb = _new_kb(conn, "soft")
    doc, ver = _new_doc(conn, ws, kb, "soft")
    gen = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, gen)
    _write_chunks(conn, gen, ver, DOC_A)
    _soft_delete(conn, doc)

    assert delete_document_chunks(conn, doc) > 0
    assert _count_chunks(conn, gen) == 0


# ==============================================================================
# 二、别误伤：只动这份文档、只动 indexed_chunks
# ==============================================================================


def test_only_target_document_is_affected(conn):
    ws, kb = _new_kb(conn, "scope")
    doc1, ver1 = _new_doc(conn, ws, kb, "scope-d1")
    doc2, ver2 = _new_doc(conn, ws, kb, "scope-d2")
    gen = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, gen)
    _write_chunks(conn, gen, ver1, DOC_A)
    kept = _write_chunks(conn, gen, ver2, DOC_B)

    delete_document_chunks(conn, doc1)

    assert _count_for_version(conn, ver1) == 0
    assert _count_for_version(conn, ver2) == kept, "同一代的其它文档一片都不能少"
    assert _count_chunks(conn, gen) == kept


def test_does_not_touch_documents_or_versions(conn):
    """只删 indexed_chunks。文档和版本行还在——软删/硬删是 2A 的事，不是我删。"""
    ws, kb = _new_kb(conn, "notouch")
    doc, ver = _new_doc(conn, ws, kb, "notouch")
    gen = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, gen)
    _write_chunks(conn, gen, ver, DOC_A)

    delete_document_chunks(conn, doc)

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT count(*) FROM documents WHERE id = %s", (doc,))
        assert cur.fetchone()[0] == 1
        cur.execute("SELECT count(*) FROM document_versions WHERE id = %s", (ver,))
        assert cur.fetchone()[0] == 1


# ==============================================================================
# 三、可重入：重复调用不是错误
# ==============================================================================


def test_returns_zero_for_unknown_document(conn):
    """传一个不存在的 UUID：返回 0，不抛。删除路径必须可重入。"""
    assert delete_document_chunks(conn, str(uuid.uuid4())) == 0


def test_second_call_returns_zero(conn):
    """2A 重试、脚本补跑都会调第二次，第二次 0 行是正常结果。"""
    ws, kb = _new_kb(conn, "twice")
    doc, ver = _new_doc(conn, ws, kb, "twice")
    gen = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, gen)
    _write_chunks(conn, gen, ver, DOC_A)

    first = delete_document_chunks(conn, doc)
    second = delete_document_chunks(conn, doc)

    assert first > 0
    assert second == 0


def test_invalid_uuid_raises_before_touching_db(conn):
    with pytest.raises(ValueError, match="不是合法 UUID"):
        delete_document_chunks(conn, "not-a-uuid")


# ==============================================================================
# 四、提交权在调用方
# ==============================================================================


def test_delete_is_reverted_by_savepoint_rollback(conn):
    """删完不提交：回滚到保存点后片段全回来。

    若函数内偷偷 commit，SAVEPOINT 会随之消失，`ROLLBACK TO SAVEPOINT` 直接报错。
    所以这条既证明"没提交"，也证明"没破坏调用方的事务结构"。
    """
    ws, kb = _new_kb(conn, "savepoint")
    doc, ver = _new_doc(conn, ws, kb, "savepoint")
    gen = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, gen)
    before = _write_chunks(conn, gen, ver, DOC_A)

    class Boom(Exception):
        pass

    with pytest.raises(Boom), conn.transaction():  # 已有事务 → 只建 SAVEPOINT
        delete_document_chunks(conn, doc)
        assert _count_chunks(conn, gen) == 0
        raise Boom

    assert _count_chunks(conn, gen) == before
