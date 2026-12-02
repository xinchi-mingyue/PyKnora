"""AUTH-10 数据层：文档删除后，旧 Chunk ID 还读不读得到。

AUTH-10 的原文是「文档删除后使用旧 Chunk ID → 拒绝，旧索引不能绕过删除」。
它天然有两层，谁都不能少：

    防线一（M3-11 提供）：删除时把片段物理删掉 —— 按 id 查就是 0 行。
    防线二（成员四提供）：即使片段还在，检索/引用也必须 join documents.deleted_at 挡住。

为什么两层都要有
================
只有防线二：片段永远留在库里，索引越滚越大，而且每个查询都得记得 join，
漏一处就是一次泄露。
只有防线一：靠"调用方记得调第 ② 步"。2A 一旦漏掉、或者中途报错回滚，
片段就静静躺着。conftest 里的 `deleted_citation` 夹具就是这么造出来的——
故意软删文档但不删片段，专门测防线二。

所以这个文件同时钉两件事，而且**必须成对出现**：
    片段在 + 过滤在  → 读不到（防线二生效）
    片段在 + 不过滤  → 读得到（证明片段真的还在，不是被别的东西挡了）
少了后一条，"读不到"可能只是因为查询写错了。

与 test_generation_rollback.py 的分工
=====================================
那边测的是 `count(*)`：删完之后，旧代次里还剩几片。
这边测的是**可读性**：拿着一个具体的 chunk id，能不能读出 content。
AUTH-10 的断言对象就是 cid，不是计数——计数为 0 只是充分条件，不是它要的结论。

数据的来路
==========
自建 workspace→kb→source→document→version，整段未提交，用例结束 rollback()。
不复用 conftest 的固定 UUID，那套被成员四的 AUTH 用例依赖着。

前置条件：`docker compose up -d`。连不上时整组 skipped，不伪装成 passed。
"""

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import tuple_row

from app.services.index_migration import (
    config_fingerprint,
    rollback_generation,
    start_generation,
)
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
        pytest.skip(
            f"数据库不可用，AUTH-10 数据层用例跳过：{type(exc).__name__}: {exc}"
        )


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
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "INSERT INTO workspaces (name) VALUES (%s) RETURNING id::text",
            (f"t-auth10-{label}-{uuid.uuid4().hex[:8]}",),
        )
        ws = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO knowledge_bases (workspace_id, name)"
            " VALUES (%s, %s) RETURNING id::text",
            (ws, f"kb-{label}"),
        )
        kb = cur.fetchone()[0]
    return ws, kb


def _new_doc(conn, ws: str, kb: str, label: str) -> tuple[str, str]:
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
        cur.execute(
            "UPDATE documents SET current_version_id = %s WHERE id = %s", (ver, doc)
        )
    return doc, ver


def _new_generation(conn, kb: str, status: str) -> str:
    gen = start_generation(conn, kb, config_fingerprint(CFG))
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE index_generations SET status = %s WHERE id = %s", (status, gen)
        )
    return gen


def _set_pointer(conn, kb: str, gen: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE knowledge_bases SET active_generation_id = %s WHERE id = %s",
            (gen, kb),
        )


def _soft_delete(conn, doc: str) -> None:
    with conn.cursor() as cur:
        cur.execute("UPDATE documents SET deleted_at = now() WHERE id = %s", (doc,))


def _write_chunks(conn, gen: str, ver: str, text: str) -> int:
    return index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=text,
        filename="",
        cfg=CFG,
    )


def _chunk_ids(conn, gen: str, ver: str) -> list[str]:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT id::text FROM indexed_chunks"
            " WHERE generation_id = %s AND document_version_id = %s"
            " ORDER BY chunk_no",
            (gen, ver),
        )
        return [r[0] for r in cur.fetchall()]


# ---------------------------------------------------------------- 两条读法


def _read_raw(conn, cid: str) -> str | None:
    """裸查：只看片段表本身，不过滤任何归属/删除状态。

    它存在的意义是当**对照组**：证明"片段还在"或"片段没了"。
    生产代码不允许这么读——它会把已删文档的内容原样吐出来。
    """
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT content FROM indexed_chunks WHERE id = %s", (cid,))
        row = cur.fetchone()
        return row[0] if row else None


def _read_citation(conn, cid: str) -> str | None:
    """`GET /citations/{cid}` 该有的取数口径：按 cid 取片段，且只取未删文档的。

    ⚠️ 这是【测试里的对照口径】，不是生产实现。生产实现在成员四的
    `app/api/citations.py`，还要叠 memberships 的角色判定（A2：无权读返 404）。
    这里只复现"删除状态必须参与过滤"这一条，别把它当成接口已经写好了。
    """
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT c.content"
            "  FROM indexed_chunks c"
            "  JOIN document_versions v ON v.id = c.document_version_id"
            "  JOIN documents d ON d.id = v.document_id"
            " WHERE c.id = %s AND d.deleted_at IS NULL",
            (cid,),
        )
        row = cur.fetchone()
        return row[0] if row else None


# ==============================================================================
# 一、阳性对照：删除之前，这个 cid 是读得到的
# ==============================================================================


def test_chunk_readable_before_delete(conn):
    """不做任何删除，同一个 cid 两条读法都能拿到正文。

    没有这条，后面所有"读不到"的断言都可能只是查询写错了。
    """
    ws, kb = _new_kb(conn, "before")
    doc, ver = _new_doc(conn, ws, kb, "before")
    gen = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, gen)
    assert _write_chunks(conn, gen, ver, DOC_A) > 0
    cid = _chunk_ids(conn, gen, ver)[0]

    raw = _read_raw(conn, cid)
    assert raw is not None and "500 元" in raw
    assert _read_citation(conn, cid) == raw


# ==============================================================================
# 二、防线一：片段被删掉，旧 cid 就是 0 行
# ==============================================================================


def test_old_chunk_id_gone_after_cleanup(conn):
    """删除清理之后，拿旧 cid 查片段表 —— 0 行，不是"有行但内容为空"。"""
    ws, kb = _new_kb(conn, "gone")
    doc, ver = _new_doc(conn, ws, kb, "gone")
    gen = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, gen)
    _write_chunks(conn, gen, ver, DOC_A)
    cid = _chunk_ids(conn, gen, ver)[0]
    assert _read_raw(conn, cid) is not None

    delete_document_chunks(conn, doc)

    assert _read_raw(conn, cid) is None, "片段行必须没了；留个空 content 也算没删干净"
    assert _read_citation(conn, cid) is None


def test_old_chunk_id_gone_in_every_generation(conn):
    """同一个版本在 G1、G2 各有一份片段，两个 cid 都必须失效。

    只删当前代次的话，G1 的那个 cid 还能读出正文 —— 这就是"旧索引绕过删除"。
    """
    ws, kb = _new_kb(conn, "allgen")
    doc, ver = _new_doc(conn, ws, kb, "allgen")
    g1 = _new_generation(conn, kb, "retired")
    g2 = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, g2)
    _write_chunks(conn, g1, ver, DOC_A)
    _write_chunks(conn, g2, ver, DOC_A)
    cid_g1 = _chunk_ids(conn, g1, ver)[0]
    cid_g2 = _chunk_ids(conn, g2, ver)[0]
    assert cid_g1 != cid_g2

    delete_document_chunks(conn, doc)

    assert _read_raw(conn, cid_g1) is None, "G1 的旧 cid 还活着 —— 只删了当前代次"
    assert _read_raw(conn, cid_g2) is None


# ==============================================================================
# 三、防线二：片段还在，但文档软删了，引用也读不到
# ==============================================================================


def test_soft_deleted_doc_blocked_without_cleanup(conn):
    """软删文档、**不清片段**（conftest 的 deleted_citation 就是这个状态）。

    裸读能拿到正文 —— 这说明片段确实还在，挡人的不是"数据消失"；
    带 deleted_at 过滤的引用读法返回 None —— 这才是防线二在起作用。
    """
    ws, kb = _new_kb(conn, "blocked")
    doc, ver = _new_doc(conn, ws, kb, "blocked")
    gen = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, gen)
    _write_chunks(conn, gen, ver, DOC_A)
    cid = _chunk_ids(conn, gen, ver)[0]

    _soft_delete(conn, doc)

    assert _read_raw(conn, cid) is not None, "对照组：片段没删，裸读本来就该读到"
    assert _read_citation(conn, cid) is None, "软删后引用必须读不到，哪怕片段还在"


def test_deleted_at_is_the_only_switch(conn):
    """片段行还在、文档行也在但已删 —— 只要 deleted_at 非空就挡。

    这条与上一条的区别：上一条走的是"引用读法"，这条显式验证
    `deleted_at IS NULL` 是唯一开关，不是靠外键或行数兜底。
    """
    ws, kb = _new_kb(conn, "hard")
    doc, ver = _new_doc(conn, ws, kb, "hard")
    gen = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, gen)
    _write_chunks(conn, gen, ver, DOC_A)
    cid = _chunk_ids(conn, gen, ver)[0]

    _soft_delete(conn, doc)

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks c"
            "  JOIN document_versions v ON v.id = c.document_version_id"
            "  JOIN documents d ON d.id = v.document_id"
            " WHERE c.id = %s AND d.deleted_at IS NULL",
            (cid,),
        )
        assert cur.fetchone()[0] == 0
        cur.execute(
            "SELECT count(*) FROM indexed_chunks c"
            "  JOIN document_versions v ON v.id = c.document_version_id"
            "  JOIN documents d ON d.id = v.document_id"
            " WHERE c.id = %s",
            (cid,),
        )
        assert cur.fetchone()[0] == 1, "对照组：不过滤时这一行就在那儿"


# ==============================================================================
# 四、回滚不能把已删的引用复活
# ==============================================================================


def test_rollback_cannot_resurrect_deleted_citation(conn):
    """删掉文档 → 回滚到旧代次 → 旧 cid 依然读不到。

    回滚只是把指针指回去，不恢复内容。这条用 cid 视角证一遍，
    与 test_generation_rollback.py 里那条 count 视角的用例互补：
    那边证明"片段数是 0"，这边证明"拿着 id 也读不出东西"。
    """
    ws, kb = _new_kb(conn, "rollback")
    doc_gone, ver_gone = _new_doc(conn, ws, kb, "gone")
    _, ver_kept = _new_doc(conn, ws, kb, "kept")
    g1 = _new_generation(conn, kb, "retired")
    _write_chunks(conn, g1, ver_gone, DOC_A)
    _write_chunks(conn, g1, ver_kept, DOC_B)
    g2 = _new_generation(conn, kb, "active")
    _write_chunks(conn, g2, ver_gone, DOC_A)
    _write_chunks(conn, g2, ver_kept, DOC_B)
    _set_pointer(conn, kb, g2)
    cid_g1_gone = _chunk_ids(conn, g1, ver_gone)[0]
    cid_g1_kept = _chunk_ids(conn, g1, ver_kept)[0]
    assert _read_citation(conn, cid_g1_gone) is not None

    delete_document_chunks(conn, doc_gone)
    _soft_delete(conn, doc_gone)
    rollback_generation(conn, kb, g1)

    assert _read_raw(conn, cid_g1_gone) is None, "G1 的片段还物理存在 —— 只删了当前代次"
    assert _read_citation(conn, cid_g1_gone) is None, "回滚把已删文档的引用复活了"
    assert _read_citation(conn, cid_g1_kept) is not None, "没删的文档必须照常可读"


def test_rollback_cannot_resurrect_when_cleanup_was_skipped(conn):
    """最坏组合：2A 漏了第 ② 步（片段一片没删）+ 回滚到旧代次。

    这时候防线一根本不存在，只剩 deleted_at 过滤在挡。它必须独立成立——
    否则"漏一次清理 + 回滚一次"就是一条完整的越权路径，而两边都以为自己没问题。
    """
    ws, kb = _new_kb(conn, "skipped")
    doc_gone, ver_gone = _new_doc(conn, ws, kb, "gone")
    _, ver_kept = _new_doc(conn, ws, kb, "kept")
    g1 = _new_generation(conn, kb, "retired")
    _write_chunks(conn, g1, ver_gone, DOC_A)
    _write_chunks(conn, g1, ver_kept, DOC_B)
    g2 = _new_generation(conn, kb, "active")
    _write_chunks(conn, g2, ver_gone, DOC_A)
    _write_chunks(conn, g2, ver_kept, DOC_B)
    _set_pointer(conn, kb, g2)
    cid_g1_gone = _chunk_ids(conn, g1, ver_gone)[0]

    _soft_delete(conn, doc_gone)  # 故意不调 delete_document_chunks
    rollback_generation(conn, kb, g1)

    assert _read_raw(conn, cid_g1_gone) is not None, (
        "对照组：片段确实还在，这一条测的是过滤"
    )
    assert _read_citation(conn, cid_g1_gone) is None, "漏清理 + 回滚 = 越权，过滤没挡住"
