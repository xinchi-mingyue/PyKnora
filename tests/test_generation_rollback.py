"""M3-06 / T3-15：回滚 `rollback_generation`（retired → active）。

五态状态机的最后一条边。这个文件要证明四件事：

    ① 回滚真的把指针切回去，且**片段一行没少**（回滚不是重建，是换读哪一份）
    ② 只认 retired：building / ready / failed / 当前 active 全部拒
    ③ 目标代次已经空了就拒绝——否则切过去等于让整个知识库静默失声
    ④ 回滚不会让已删文档复活（AUTH-10 在数据层的可自证形式）

第 ④ 条需要 `delete_document_chunks` 配合，是本文件里唯一跨模块的用例。

数据的来路
==========
自建 workspace→kb→source→document→version，整段未提交，用例结束 rollback()。
不复用 conftest 的 doc_a / gen_a —— 成员四的 AUTH 测试依赖那套固定 UUID，
多一代索引就会让他们的检索断言漂移。

前置条件：`docker compose up -d`。连不上时整组 skipped，不伪装成 passed。
"""

import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import tuple_row

from app.services.index_migration import (
    GenerationStateError,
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
        pytest.skip(f"数据库不可用，回滚用例跳过：{type(exc).__name__}: {exc}")


@pytest.fixture
def conn():
    c = _connect()
    try:
        yield c
    finally:
        c.rollback()
        c.close()


# ---------------------------------------------------------------- 造数据
# ⚠️ 以下 helper 是【测试替身·扮演 2A 与切换脚本】，只活在未提交事务里，禁止进 app/。


def _new_kb(conn, label: str) -> tuple[str, str]:
    """造 workspace + kb，返回 (workspace_id, kb_id)。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "INSERT INTO workspaces (name) VALUES (%s) RETURNING id::text",
            (f"t-m306-{label}-{uuid.uuid4().hex[:8]}",),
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
    """造 source + document + version，返回 (document_id, version_id)。"""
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


def _new_generation(conn, kb: str, status: str = "building") -> str:
    """用正式入口建代次，再改成想要的起点状态（绕过状态机只为构造用例）。"""
    gen = start_generation(conn, kb, config_fingerprint(CFG))
    _set_status(conn, gen, status)
    return gen


def _set_status(conn, gen: str, status: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE index_generations SET status = %s WHERE id = %s", (status, gen)
        )


def _status(conn, gen: str) -> str:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT status FROM index_generations WHERE id = %s", (gen,))
        return cur.fetchone()[0]


def _pointer(conn, kb: str):
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT active_generation_id::text FROM knowledge_bases WHERE id = %s",
            (kb,),
        )
        return cur.fetchone()[0]


def _set_pointer(conn, kb: str, gen) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE knowledge_bases SET active_generation_id = %s WHERE id = %s",
            (gen, kb),
        )


def _count_chunks(conn, gen: str) -> int:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks WHERE generation_id = %s", (gen,)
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


def _active_generation_count(conn, kb: str) -> int:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM index_generations"
            " WHERE kb_id = %s AND status = 'active'",
            (kb,),
        )
        return cur.fetchone()[0]


def _post_activation_state(conn, label: str):
    """造出「G1 已退休、G2 正上线」——也就是一次 activate 之后的状态。

    返回 (ws, kb, g1, g2, ver)。两代都写了同一份文档的片段。
    """
    ws, kb = _new_kb(conn, label)
    _, ver = _new_doc(conn, ws, kb, label)
    g1 = _new_generation(conn, kb, "retired")
    _write_chunks(conn, g1, ver, DOC_A)
    g2 = _new_generation(conn, kb, "active")
    _write_chunks(conn, g2, ver, DOC_A)
    _set_pointer(conn, kb, g2)
    return ws, kb, g1, g2, ver


# ==============================================================================
# 一、回滚成功：指针切回去，片段一行没少
# ==============================================================================


def test_rollback_restores_previous_generation(conn):
    _, kb, g1, g2, _ = _post_activation_state(conn, "ok")

    assert rollback_generation(conn, kb, g1) is None

    assert _pointer(conn, kb) == g1
    assert _status(conn, g1) == "active"
    assert _status(conn, g2) == "retired"
    assert _active_generation_count(conn, kb) == 1, "该 kb 恰好一个 active"


def test_rollback_keeps_chunks_untouched(conn):
    """回滚是"换读哪一份"，不是重建。片段数前后必须完全一致。"""
    _, kb, g1, g2, _ = _post_activation_state(conn, "chunks")
    n1 = _count_chunks(conn, g1)
    n2 = _count_chunks(conn, g2)

    rollback_generation(conn, kb, g1)

    assert _count_chunks(conn, g1) == n1
    assert _count_chunks(conn, g2) == n2


def test_rollback_is_symmetric(conn):
    """回滚两次等于切回来：G2 → G1 → G2，每次状态都翻面。"""
    _, kb, g1, g2, _ = _post_activation_state(conn, "sym")

    rollback_generation(conn, kb, g1)
    assert (_status(conn, g1), _status(conn, g2)) == ("active", "retired")

    rollback_generation(conn, kb, g2)
    assert (_status(conn, g1), _status(conn, g2)) == ("retired", "active")
    assert _pointer(conn, kb) == g2


def test_rollback_cleans_up_orphan_actives(conn):
    """指针指 A、B 也是 active 的脏状态，回滚一次要收干净。

    退休按 kb_id + status='active' 扫，不按指针：按指针只会退休 A，B 留在
    active。所以 B 必须是**指针没指着**的那一代——否则两种写法结果相同，
    这条用例就白写了（这条是变异测试抓出来的：第一版把孤儿写成了指针目标）。
    """
    ws, kb = _new_kb(conn, "orphan")
    _, ver = _new_doc(conn, ws, kb, "orphan")
    pointed = _new_generation(conn, kb, "active")
    stray = _new_generation(conn, kb, "active")  # 没被指针指着，却也是 active
    target = _new_generation(conn, kb, "retired")
    _write_chunks(conn, target, ver, DOC_A)
    _set_pointer(conn, kb, pointed)

    rollback_generation(conn, kb, target)

    assert _status(conn, pointed) == "retired"
    assert _status(conn, stray) == "retired", "没被指针指着的 active 也要收掉"
    assert _status(conn, target) == "active"
    assert _pointer(conn, kb) == target
    assert _active_generation_count(conn, kb) == 1


# ==============================================================================
# 二、只认 retired：四种别的状态各拒一次
# ==============================================================================


@pytest.mark.parametrize(
    "status",
    ["building", "ready", "failed", "active"],
)
def test_rollback_rejects_non_retired_target(conn, status):
    """building/ready/failed 都不许回滚；active 就是"重复回滚"，也该拒。"""
    ws, kb = _new_kb(conn, f"rej-{status}")
    _, ver = _new_doc(conn, ws, kb, f"rej-{status}")
    target = _new_generation(conn, kb, "retired")
    _write_chunks(conn, target, ver, DOC_A)
    current = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, current)
    _set_status(conn, target, status)

    with pytest.raises(GenerationStateError, match="只有 retired"):
        rollback_generation(conn, kb, target)

    assert _pointer(conn, kb) == current, "拒绝时指针一个字节都不能动"


def test_repeated_rollback_is_rejected(conn):
    """回滚成功后再拿同一代回滚一次：它已经是 active 了，必须拒。"""
    _, kb, g1, _, _ = _post_activation_state(conn, "repeat")

    rollback_generation(conn, kb, g1)
    with pytest.raises(GenerationStateError, match="只有 retired"):
        rollback_generation(conn, kb, g1)

    assert _status(conn, g1) == "active"


def test_rollback_rejects_generation_of_other_kb(conn):
    """跨库代次：表上没有外键（契约 B5），只能在这一层拦。"""
    _, kb_a, _, g2, _ = _post_activation_state(conn, "cross-a")
    ws_b, kb_b = _new_kb(conn, "cross-b")
    _, ver_b = _new_doc(conn, ws_b, kb_b, "cross-b")
    foreign = _new_generation(conn, kb_b, "retired")
    _write_chunks(conn, foreign, ver_b, DOC_B)

    with pytest.raises(GenerationStateError, match="属于知识库"):
        rollback_generation(conn, kb_a, foreign)

    assert _status(conn, foreign) == "retired"
    assert _pointer(conn, kb_a) == g2, "跨库请求被拒后指针不能动"


def test_rollback_rejects_deleted_knowledge_base(conn):
    _, kb, g1, _, _ = _post_activation_state(conn, "deleted")
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE knowledge_bases SET deleted_at = now() WHERE id = %s", (kb,)
        )

    with pytest.raises(GenerationStateError, match="已逻辑删除"):
        rollback_generation(conn, kb, g1)


def test_rollback_rejects_unknown_ids(conn):
    _, kb, g1, _, _ = _post_activation_state(conn, "unknown")

    with pytest.raises(LookupError, match="知识库不存在"):
        rollback_generation(conn, str(uuid.uuid4()), g1)
    with pytest.raises(LookupError, match="代次不存在"):
        rollback_generation(conn, kb, str(uuid.uuid4()))


def test_rollback_rejects_invalid_uuid(conn):
    with pytest.raises(ValueError, match="不是合法 UUID"):
        rollback_generation(conn, "not-a-uuid", "also-bad")


# ==============================================================================
# 三、空代次守卫：切过去等于让知识库静默失声
# ==============================================================================


def test_rollback_rejects_empty_target(conn):
    """目标 retired 代次的片段被删光了 → 拒绝，别把线上切到一片空白。"""
    ws, kb = _new_kb(conn, "empty")
    _, ver = _new_doc(conn, ws, kb, "empty")
    target = _new_generation(conn, kb, "retired")  # 一片都没写
    current = _new_generation(conn, kb, "active")
    _write_chunks(conn, current, ver, DOC_A)
    _set_pointer(conn, kb, current)

    with pytest.raises(GenerationStateError, match="一个片段都没有"):
        rollback_generation(conn, kb, target)

    assert _pointer(conn, kb) == current
    assert _status(conn, target) == "retired"


# ==============================================================================
# 四、提交权在调用方
# ==============================================================================


def test_rollback_is_reverted_by_savepoint_rollback(conn):
    """回滚三步是同一个事务：保存点回滚后指针与状态全部还原，没有半切状态。"""
    _, kb, g1, g2, _ = _post_activation_state(conn, "savepoint")

    class Boom(Exception):
        pass

    with pytest.raises(Boom), conn.transaction():  # 已有事务 → 只建 SAVEPOINT
        rollback_generation(conn, kb, g1)
        assert _pointer(conn, kb) == g1  # 事务内已生效
        raise Boom

    assert _pointer(conn, kb) == g2, "回滚到保存点后指针必须回到 G2"
    assert _status(conn, g1) == "retired"
    assert _status(conn, g2) == "active"


# ==============================================================================
# 五、AUTH-10 的数据层形态：回滚不复活已删文档
# ==============================================================================


def test_deleted_document_does_not_come_back_after_rollback(conn):
    """删掉一份文档的片段后再回滚，旧代次里它也必须还是空的。

    这是 AUTH-11 "旧代次读受限文档仍被拒"的**数据前提**：403/404 由成员四的
    端点 + 成员一的 require() 决定，但前提是旧代次里压根没有它的片段。
    只要 delete_document_chunks 漏了一代，这里就会看到片段回来。
    """
    ws, kb = _new_kb(conn, "auth10")
    doc_gone, ver_gone = _new_doc(conn, ws, kb, "gone")
    _, ver_kept = _new_doc(conn, ws, kb, "kept")
    g1 = _new_generation(conn, kb, "retired")
    _write_chunks(conn, g1, ver_gone, DOC_A)
    _write_chunks(conn, g1, ver_kept, DOC_B)
    g2 = _new_generation(conn, kb, "active")
    _write_chunks(conn, g2, ver_gone, DOC_A)
    kept_chunks = _write_chunks(conn, g2, ver_kept, DOC_B)
    _set_pointer(conn, kb, g2)

    # 2A 删除四步的第 ② 步：只删被删的那一份
    assert delete_document_chunks(conn, doc_gone) > 0

    rollback_generation(conn, kb, g1)

    assert _status(conn, g1) == "active"
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks WHERE generation_id = %s"
            " AND document_version_id = %s",
            (g1, ver_gone),
        )
        assert cur.fetchone()[0] == 0, "回滚后旧代次里不能有已删文档的片段"
        cur.execute(
            "SELECT count(*) FROM indexed_chunks WHERE generation_id = %s"
            " AND document_version_id = %s",
            (g1, ver_kept),
        )
        assert cur.fetchone()[0] > 0, "没删的文档必须照常可检索"
    assert _count_chunks(conn, g2) == kept_chunks
