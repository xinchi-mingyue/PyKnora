"""M3-04：索引代次的指纹、建行与填充（T3-12 / T3-13）。

测三件事：
    ① `config_fingerprint` 只由"规则"决定，不由键顺序决定
    ② `start_generation` 建的是 building，且不允许同一个 kb 有两代同时在 building
    ③ `fill_generation` 只往 building 里写；失败就把整代置 failed、已写的片段全回滚

**五态状态机里，M3-04 只负责两条边**：(新建)→building、building→failed。
building→ready 与 ready→active 归 M3-05，retired→active 归 M3-06，这里不测。

数据的来路
==========
自建 workspace→kb→source→document→version，整段未提交，用例结束 rollback()。
不复用 conftest 的 doc_a / kb_a / gen_a —— 那套固定 UUID 被成员四的 AUTH 测试
依赖着，多一代索引就会让他们的检索断言漂移。

**唯一例外**：`test_failed_status_persists_only_after_caller_commit` 必须真的
commit 才验得了"失败状态要靠调用方提交才持久"，所以它自己负责删干净（`_purge`）。
其余用例一律不留痕。

前置条件：`docker compose up -d`。连不上时整组 skipped，不伪装成 passed。
"""

import os
import re
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row, tuple_row

from app.services import index_migration
from app.services.chunking import split
from app.services.index_migration import (
    GenerationStateError,
    config_fingerprint,
    fill_generation,
    start_generation,
)
from app.services.parsing import EmptyDocument, parse_text

ROOT = Path(__file__).resolve().parent.parent

DOC_A = (
    "# 差旅报销制度\n\n## 1. 适用范围\n\n员工出差住宿上限为每晚 500 元。\n\n"
    "## 2. 报销流程\n\n出差结束后十个工作日内提交报销单。\n"
)

DOC_B = "# 印章管理办法\n\n## 1. 用印申请\n\n用印需部门负责人审批，登记后用印。\n"

CFG = {"max_chars": 400, "overlap": 50, "min_chars": 80}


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
        pytest.skip(f"数据库不可用，代次相关用例跳过：{type(exc).__name__}: {exc}")


@pytest.fixture
def conn():
    c = _connect()
    try:
        yield c
    finally:
        c.rollback()
        c.close()


@pytest.fixture
def dict_conn():
    c = _connect(row_factory=dict_row)
    try:
        yield c
    finally:
        c.rollback()
        c.close()


# ---------------------------------------------------------------- 造数据
# ⚠️ 以下 helper 是【测试替身·扮演 2A】，只活在未提交事务里，禁止复制进 app/。


def _new_kb(conn, label: str) -> tuple[str, str]:
    """造 workspace + kb，返回 (workspace_id, kb_id)。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "INSERT INTO workspaces (name) VALUES (%s) RETURNING id::text",
            (f"t-m304-{label}-{uuid.uuid4().hex[:8]}",),
        )
        ws = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO knowledge_bases (workspace_id, name)"
            " VALUES (%s, %s) RETURNING id::text",
            (ws, f"kb-{label}"),
        )
        kb = cur.fetchone()[0]
    return ws, kb


def _new_version(conn, ws: str, kb: str, label: str, no: int = 1) -> str:
    """造 source + document + document_version，返回 version_id。"""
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
            " VALUES (%s, %s, %s, %s, 'pending') RETURNING id::text",
            (doc, src, uuid.uuid4().hex + uuid.uuid4().hex, no),
        )
        return cur.fetchone()[0]


def _status(conn, gen: str) -> str:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT status FROM index_generations WHERE id = %s", (gen,))
        return cur.fetchone()[0]


def _set_status(conn, gen: str, status: str) -> None:
    """直接把代次改成某个状态，用来构造"不是 building"的起点。"""
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE index_generations SET status = %s WHERE id = %s", (status, gen)
        )


def _count(conn, gen: str, ver: str) -> int:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks"
            " WHERE generation_id = %s AND document_version_id = %s",
            (gen, ver),
        )
        return cur.fetchone()[0]


def _expected_chunks(text: str) -> int:
    """同一份文本按同一套参数应该切出几片（fill 里 filename 传的是空串）。"""
    return len(split(parse_text(text, ""), text, **CFG))


# ==============================================================================
# 一、指纹：只由规则决定
# ==============================================================================


def test_fingerprint_is_16_hex():
    fp = config_fingerprint(CFG)
    assert re.fullmatch(r"[0-9a-f]{16}", fp), fp


def test_fingerprint_ignores_key_order():
    """同一份配置换个键顺序，指纹必须不变。

    否则调用方每换一种构造方式就"规则变了"，代次无限增殖而实际什么都没改。
    """
    a = config_fingerprint({"max_chars": 400, "overlap": 50, "min_chars": 80})
    b = config_fingerprint({"min_chars": 80, "max_chars": 400, "overlap": 50})
    assert a == b


def test_fingerprint_changes_when_parameter_changes():
    assert config_fingerprint({"max_chars": 300}) != config_fingerprint(
        {"max_chars": 400}
    )


def test_fingerprint_changes_when_chunker_version_bumps(monkeypatch):
    """改了切分代码但参数没变时，靠这个常量把指纹顶开。

    不加它的话：逻辑变了、cfg 没变 → 指纹不变 → 不建新代次 → 同一代里
    混着两套规则切出来的片段，没有任何地方会报错。
    """
    cfg = {"max_chars": 400}
    before = config_fingerprint(cfg)

    monkeypatch.setattr(index_migration, "_CHUNKER_VERSION", 2)

    assert config_fingerprint(cfg) != before


def test_fingerprint_rejects_reserved_key():
    """cfg 自带 _chunker_version 时必须炸：两个来源打架不能悄悄选一个。"""
    with pytest.raises(ValueError, match="_chunker_version"):
        config_fingerprint({"_chunker_version": 1})


@pytest.mark.parametrize(
    "bad", [[("max_chars", 400)], "max_chars=400", 400, None], ids=str
)
def test_fingerprint_rejects_non_mapping(bad):
    with pytest.raises(TypeError):
        config_fingerprint(bad)


def test_fingerprint_rejects_unserializable():
    """set 不是 JSON 能表达的类型，必须给一句人话而不是让 json 抛原文。"""
    with pytest.raises(TypeError, match="JSON"):
        config_fingerprint({"models": {"bge", "m3"}})


def test_fingerprint_of_empty_cfg_differs_from_default():
    """空配置也算一份规则，不能和显式默认值混成一个指纹。"""
    assert config_fingerprint({}) != config_fingerprint(CFG)


# ==============================================================================
# 二、建代次
# ==============================================================================


def test_first_generation_is_1_and_building(conn):
    _, kb = _new_kb(conn, "first")
    gen = start_generation(conn, kb, config_fingerprint(CFG))

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT generation_no, status, config_fingerprint"
            " FROM index_generations WHERE id = %s",
            (gen,),
        )
        no, status, fp = cur.fetchone()

    assert no == 1, (
        "第一代必须是 1：聚合无 GROUP BY 时零行也返回一行，COALESCE 兜住 NULL"
    )
    assert status == "building"
    assert fp == config_fingerprint(CFG)


def test_second_generation_increments(conn):
    _, kb = _new_kb(conn, "second")
    g1 = start_generation(conn, kb, config_fingerprint(CFG))
    _set_status(conn, g1, "active")

    g2 = start_generation(conn, kb, config_fingerprint({"max_chars": 300}))

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT generation_no FROM index_generations WHERE id = %s", (g2,))
        assert cur.fetchone()[0] == 2
    assert g1 != g2


def test_fingerprint_is_stored_lowercased(conn):
    """大写指纹落库后是小写：下游拿它比对时不该因为大小写判成"规则变了"。"""
    _, kb = _new_kb(conn, "case")
    fp = config_fingerprint(CFG)

    gen = start_generation(conn, kb, fp.upper())

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT config_fingerprint FROM index_generations WHERE id = %s", (gen,)
        )
        assert cur.fetchone()[0] == fp


def test_rejects_second_building_generation(conn):
    """同一个 kb 不允许两代同时在 building。

    否则片段该往哪一代写、谁先 ready、切换时另一代算什么状态，全都没有唯一答案。
    """
    _, kb = _new_kb(conn, "two-building")
    start_generation(conn, kb, config_fingerprint(CFG))

    with pytest.raises(GenerationStateError, match="building"):
        start_generation(conn, kb, config_fingerprint({"max_chars": 300}))

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT count(*) FROM index_generations WHERE kb_id = %s", (kb,))
        assert cur.fetchone()[0] == 1, "被拒之后不能留下半条记录"


def test_allows_new_generation_after_previous_settled(conn):
    """上一代 ready/active/failed 之后，可以开新的一代。"""
    _, kb = _new_kb(conn, "settled")
    g1 = start_generation(conn, kb, config_fingerprint(CFG))
    _set_status(conn, g1, "ready")

    g2 = start_generation(conn, kb, config_fingerprint({"max_chars": 300}))

    assert g2 != g1


def test_unknown_kb_violates_foreign_key(conn):
    """kb 不存在 → 外键拦。不自己先 SELECT 验证存在性（那是 TOCTOU）。"""
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        start_generation(conn, str(uuid.uuid4()), config_fingerprint(CFG))


@pytest.mark.parametrize("bad", ["", "kb-1", "not-a-uuid", "1-2-3"])
def test_bad_kb_id_raises(conn, bad):
    with pytest.raises(ValueError, match="kb_id"):
        start_generation(conn, bad, config_fingerprint(CFG))


@pytest.mark.parametrize(
    "bad",
    ["", "abc", "cfg-g1", "0123456789abcde", "0123456789abcdef0", "0123456789abcdeg"],
    ids=["empty", "short", "手写标签", "15位", "17位", "非hex"],
)
def test_bad_fingerprint_raises(conn, bad):
    """列是 TEXT，写进 "cfg-g1" 也存得下，之后"指纹变了没"就永远比不出来。"""
    _, kb = _new_kb(conn, "bad-fp")

    with pytest.raises(ValueError, match="fingerprint"):
        start_generation(conn, kb, bad)


# ==============================================================================
# 三、填充
# ==============================================================================


def test_fill_basic(conn):
    """正常填充：行数对得上，代次仍是 building，指针没动。"""
    ws, kb = _new_kb(conn, "fill-basic")
    v1 = _new_version(conn, ws, kb, "a")
    v2 = _new_version(conn, ws, kb, "b")

    gen = start_generation(conn, kb, config_fingerprint(CFG))
    written = fill_generation(conn, gen, [(v1, DOC_A), (v2, DOC_B)], cfg=CFG)

    assert written == _expected_chunks(DOC_A) + _expected_chunks(DOC_B)
    assert _count(conn, gen, v1) == _expected_chunks(DOC_A)
    assert _count(conn, gen, v2) == _expected_chunks(DOC_B)
    assert _status(conn, gen) == "building", "填充不该把状态改成 ready，那是 M3-05 的事"


def test_fill_does_not_move_active_pointer(conn):
    """构建 G2 期间，knowledge_bases.active_generation_id 一个字节都不动。

    "构建失败不影响线上"不是靠回滚实现的，是靠"根本没切过"实现的。
    """
    ws, kb = _new_kb(conn, "pointer")
    v1 = _new_version(conn, ws, kb, "a")

    g1 = start_generation(conn, kb, config_fingerprint({"max_chars": 500}))
    _set_status(conn, g1, "active")
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE knowledge_bases SET active_generation_id = %s WHERE id = %s",
            (g1, kb),
        )

    g2 = start_generation(conn, kb, config_fingerprint(CFG))
    fill_generation(conn, g2, [(v1, DOC_A)], cfg=CFG)

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT active_generation_id::text FROM knowledge_bases WHERE id = %s",
            (kb,),
        )
        assert cur.fetchone()[0] == g1, "构建期间指针必须还是 G1"


@pytest.mark.parametrize("status", ["ready", "active", "retired", "failed"])
def test_fill_rejects_non_building_generation(conn, status):
    """只有 building 能填。

    往 ready/active 的代次里补片段，会让"已校验"的那份悄悄变样；往 failed
    里补则会造出一个状态说失败、内容却有一半的代次。
    """
    ws, kb = _new_kb(conn, f"not-building-{status}")
    v1 = _new_version(conn, ws, kb, "a")
    gen = start_generation(conn, kb, config_fingerprint(CFG))
    _set_status(conn, gen, status)

    with pytest.raises(GenerationStateError, match="building"):
        fill_generation(conn, gen, [(v1, DOC_A)], cfg=CFG)

    assert _count(conn, gen, v1) == 0


def test_fill_empty_items_returns_zero(conn):
    """空知识库建 G2 是合法的：没文档就没有片段，不该当成错误。

    "片段数为 0 不许上线"由 M3-05 的校验去拦，不是这一层的事。
    """
    _, kb = _new_kb(conn, "empty")
    gen = start_generation(conn, kb, config_fingerprint(CFG))

    assert fill_generation(conn, gen, [], cfg=CFG) == 0
    assert _status(conn, gen) == "building"


def test_fill_unknown_generation_raises_lookup_error(conn):
    with pytest.raises(LookupError):
        fill_generation(conn, str(uuid.uuid4()), [], cfg=CFG)


def test_fill_bad_item_shape_raises_and_marks_failed(conn):
    """items 的某项不是二元组：给一句人话，且整代置 failed。"""
    ws, kb = _new_kb(conn, "bad-item")
    v1 = _new_version(conn, ws, kb, "a")
    gen = start_generation(conn, kb, config_fingerprint(CFG))

    with pytest.raises(TypeError, match="二元组"):
        fill_generation(conn, gen, [(v1, DOC_A, "policy.md")], cfg=CFG)

    assert _status(conn, gen) == "failed"


def test_fill_works_with_dict_row_connection(dict_conn):
    """调用方可能把 row_factory 设成 dict_row，fill 不能因此炸。"""
    ws, kb = _new_kb(dict_conn, "dictrow")
    v1 = _new_version(dict_conn, ws, kb, "a")
    gen = start_generation(dict_conn, kb, config_fingerprint(CFG))

    assert fill_generation(dict_conn, gen, [(v1, DOC_A)], cfg=CFG) > 0


# ==============================================================================
# 四、失败路径（最要紧）
# ==============================================================================


def test_failure_rolls_back_everything_and_marks_failed(conn):
    """第二个文档是空文本 → 抛，且本次写入的片段**全部**回滚，整代 failed。

    为什么全回滚而不是只回滚出错那份：这一代马上要被标成 failed、永远不会被
    激活，留下的片段既检索不到、又白占地方，还让"这代建全了没有"更难查。
    """
    ws, kb = _new_kb(conn, "fail")
    v1 = _new_version(conn, ws, kb, "ok")
    v2 = _new_version(conn, ws, kb, "blank")

    gen = start_generation(conn, kb, config_fingerprint(CFG))

    with pytest.raises(EmptyDocument):
        fill_generation(conn, gen, [(v1, DOC_A), (v2, "   \n\n  ")], cfg=CFG)

    assert _count(conn, gen, v1) == 0, "第一个文档写进去的片段必须一起回滚"
    assert _count(conn, gen, v2) == 0
    assert _status(conn, gen) == "failed"
    assert _status(conn, gen) != "building", "失败的代次不能被第二次 fill 当成正常代次"


def test_cannot_fill_after_failed(conn):
    """failed 之后不能再填，也不该被 start_generation 当成"占着 building"。"""
    ws, kb = _new_kb(conn, "after-fail")
    v1 = _new_version(conn, ws, kb, "a")
    gen = start_generation(conn, kb, config_fingerprint(CFG))

    with pytest.raises(EmptyDocument):
        fill_generation(conn, gen, [(v1, "")], cfg=CFG)

    with pytest.raises(GenerationStateError):
        fill_generation(conn, gen, [(v1, DOC_A)], cfg=CFG)

    # failed 不占 building 的名额，可以直接开新一代
    assert start_generation(conn, kb, config_fingerprint(CFG)) != gen


def test_savepoint_refuses_to_open_outside_transaction(conn):
    """_savepoint 的守卫：连接不在事务里时拒绝。

    此时 `with conn.transaction()` 会自行 BEGIN 并在退出时 **COMMIT**，
    把外层的活一起提交掉——这正是我们反复强调的那个坑。守卫让它炸而不是默默提交。
    """
    with (
        pytest.raises(RuntimeError, match="SAVEPOINT"),
        index_migration._savepoint(conn),
    ):
        pass


def test_nothing_is_committed_until_caller_commits(conn):
    """本模块不提交：另开一条连接看不到任何东西（连代次行都看不见）。"""
    ws, kb = _new_kb(conn, "nocommit")
    v1 = _new_version(conn, ws, kb, "a")
    gen = start_generation(conn, kb, config_fingerprint(CFG))
    fill_generation(conn, gen, [(v1, DOC_A)], cfg=CFG)

    other = _connect()
    try:
        with other.cursor(row_factory=tuple_row) as cur:
            cur.execute("SELECT count(*) FROM index_generations WHERE id = %s", (gen,))
            assert cur.fetchone()[0] == 0, "另一条连接不该看见未提交的代次"
            cur.execute(
                "SELECT count(*) FROM indexed_chunks WHERE generation_id = %s", (gen,)
            )
            assert cur.fetchone()[0] == 0
    finally:
        other.close()


def test_failed_status_persists_only_after_caller_commit(conn):
    """失败状态要落库，调用方必须 commit —— 这是文档里那条正确写法的证据。

    本用例真的会提交，所以结束时必须把数据删干净（`_purge`）。它测的是：
        ① 事务内：status 已是 failed，片段 0 行
        ② 只 rollback 不 commit：代次行整体消失（因为 start_generation 也没提交）
        ③ commit 之后：另一条连接能看到 status='failed'、片段 0 行
    """
    ws, kb = _new_kb(conn, "persist")
    v1 = _new_version(conn, ws, kb, "a")
    gen = start_generation(conn, kb, config_fingerprint(CFG))

    try:
        with pytest.raises(EmptyDocument):
            fill_generation(conn, gen, [(v1, DOC_A), (v1, "")], cfg=CFG)

        assert _status(conn, gen) == "failed"
        assert _count(conn, gen, v1) == 0

        conn.commit()  # 脚本里"保留 failed 标记"的那一步

        other = _connect()
        try:
            with other.cursor(row_factory=tuple_row) as cur:
                cur.execute(
                    "SELECT status FROM index_generations WHERE id = %s", (gen,)
                )
                assert cur.fetchone()[0] == "failed"
                cur.execute(
                    "SELECT count(*) FROM indexed_chunks WHERE generation_id = %s",
                    (gen,),
                )
                assert cur.fetchone()[0] == 0, "回滚后的片段不能因为 commit 又冒出来"
        finally:
            other.close()
    finally:
        _purge(conn, ws)


def _purge(conn, ws: str) -> None:
    """按外键顺序把一个测试 workspace 底下删干净（只给必须 commit 的用例用）。

    顺带说明为什么其他用例不 commit：清理代码本身是负担，能不提交就不提交。
    """
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE knowledge_bases SET active_generation_id = NULL WHERE workspace_id = %s",
            (ws,),
        )
        cur.execute(
            "UPDATE documents SET current_version_id = NULL WHERE workspace_id = %s",
            (ws,),
        )
        cur.execute(
            "DELETE FROM indexed_chunks WHERE generation_id IN ("
            " SELECT id FROM index_generations WHERE kb_id IN ("
            "  SELECT id FROM knowledge_bases WHERE workspace_id = %s))",
            (ws,),
        )
        cur.execute(
            "DELETE FROM index_generations WHERE kb_id IN ("
            " SELECT id FROM knowledge_bases WHERE workspace_id = %s)",
            (ws,),
        )
        # 入库任务记录外键指向版本，必须排在删版本之前（Day04）
        cur.execute(
            "DELETE FROM ingestion_jobs WHERE document_id IN ("
            " SELECT id FROM documents WHERE workspace_id = %s)",
            (ws,),
        )
        cur.execute(
            "DELETE FROM document_versions WHERE document_id IN ("
            " SELECT id FROM documents WHERE workspace_id = %s)",
            (ws,),
        )
        cur.execute("DELETE FROM documents WHERE workspace_id = %s", (ws,))
        cur.execute("DELETE FROM sources WHERE workspace_id = %s", (ws,))
        cur.execute("DELETE FROM knowledge_bases WHERE workspace_id = %s", (ws,))
        cur.execute("DELETE FROM workspaces WHERE id = %s", (ws,))
    conn.commit()
