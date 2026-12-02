"""M3-05：代次校验与激活（T3-14）。

测三件事：
    ① `validate_generation` 四项检查各能拦住什么，全过才把 building 推进到 ready
    ② 校验不过时代次被废掉（清片段 + failed），且**要靠调用方 commit 才持久**
    ③ `activate_generation` 只认「属于自己的、ready 的」代次；切换后旧 active 退休、
       指针指向新代次、该 kb 恰好一个 active

**五态状态机里，M3-05 负责三条边**：building→ready、ready→active、旧 active→retired。
(新建)→building、building→failed 归 M3-04；retired→active 归 M3-06，这里不测。

数据的来路
==========
自建 workspace→kb→source→document→version，整段未提交，用例结束 rollback()。
不复用 conftest 的 doc_a / kb_a / gen_a —— 那套固定 UUID 被成员四的 AUTH 测试
依赖着，多一代索引就会让他们的检索断言漂移。

**两个例外**：`test_failed_state_needs_caller_commit` 与 `test_validate_does_not_commit`
要证明"提交权在调用方"，必须真的（或真的不）提交，各自负责清干净。

前置条件：`docker compose up -d`。连不上时整组 skipped，不伪装成 passed。
"""

import json
import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import tuple_row

from app.services.index_migration import (
    GenerationStateError,
    ValidationError,
    activate_generation,
    config_fingerprint,
    fill_generation,
    start_generation,
    validate_generation,
)
from app.services.indexing import index_version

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
        pytest.skip(f"数据库不可用，代次切换用例跳过：{type(exc).__name__}: {exc}")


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
            (f"t-m305-{label}-{uuid.uuid4().hex[:8]}",),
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
    conn,
    ws: str,
    kb: str,
    label: str,
    *,
    parse_status: str = "ready",
    current: bool = True,
) -> tuple[str, str]:
    """造 source + document + version，返回 (document_id, version_id)。

    `current=True` 时把 documents.current_version_id 指到这个版本——
    覆盖面检查只认当前版本，不指过去的话它压根不参与对账。
    """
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
            " VALUES (%s, %s, %s, 1, %s) RETURNING id::text",
            (doc, src, uuid.uuid4().hex + uuid.uuid4().hex, parse_status),
        )
        ver = cur.fetchone()[0]
        if current:
            cur.execute(
                "UPDATE documents SET current_version_id = %s WHERE id = %s",
                (ver, doc),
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


def _insert_chunk(conn, gen: str, ver: str, *, content: str, pos: str) -> None:
    """直接插一片，用来构造"位置坏掉""串库"这类正常流程造不出来的坏数据。"""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO indexed_chunks"
            " (generation_id, document_version_id, chunk_no, content, source_position)"
            " VALUES (%s, %s, 1, %s, %s)",
            (gen, ver, content, pos),
        )


def _overwrite_position(conn, gen: str, raw: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE indexed_chunks SET source_position = %s WHERE generation_id = %s",
            (raw, gen),
        )


def _ready_generation_with_one_doc(conn, label: str):
    """建一个「一份文档 + 片段齐全」的 building 代次，返回 (ws, kb, gen, ver)。"""
    ws, kb = _new_kb(conn, label)
    _, ver = _new_doc(conn, ws, kb, label)
    gen = _new_generation(conn, kb)
    _write_chunks(conn, gen, ver, DOC_A)
    return ws, kb, gen, ver


# ==============================================================================
# 一、validate：全过才 ready
# ==============================================================================


def test_validate_marks_ready(conn):
    _, kb, gen, _ = _ready_generation_with_one_doc(conn, "ok")
    before = _count_chunks(conn, gen)

    assert validate_generation(conn, gen) is None

    assert _status(conn, gen) == "ready"
    assert _count_chunks(conn, gen) == before, "校验不该动片段"


def test_validate_does_not_touch_pointer(conn):
    """校验只是把代次推进到 ready，线上读的还得是旧代次。"""
    ws, kb = _new_kb(conn, "ptr")
    _, ver = _new_doc(conn, ws, kb, "ptr")
    # 先建旧代次并立刻置 active：否则它会以 building 姿态挡住下一次 start_generation
    old = _new_generation(conn, kb, "active")
    _set_pointer(conn, kb, old)

    gen = _new_generation(conn, kb)
    _write_chunks(conn, gen, ver, DOC_A)

    validate_generation(conn, gen)

    assert _status(conn, gen) == "ready"
    assert _pointer(conn, kb) == old
    assert _status(conn, old) == "active"


# ==============================================================================
# 二、四项检查各拦一种坏数据
# ==============================================================================


def test_empty_generation_is_rejected_and_abandoned(conn):
    """0 片上线 = 检索永久返回空。"""
    _, kb = _new_kb(conn, "empty")
    gen = _new_generation(conn, kb)

    with pytest.raises(ValidationError, match="一个片段都没有"):
        validate_generation(conn, gen)

    assert _status(conn, gen) == "failed"


def test_foreign_chunk_is_rejected(conn):
    """把 A 库的片段挂进 B 库的代次：检索会跨区泄露。"""
    ws1, kb1 = _new_kb(conn, "own1")
    ws2, kb2 = _new_kb(conn, "own2")
    _, ver2 = _new_doc(conn, ws2, kb2, "own2")
    gen = _new_generation(conn, kb1)
    _insert_chunk(
        conn,
        gen,
        ver2,
        content="财务部专用制度",
        pos='{"char_start": 0, "char_end": 7, "section": null}',
    )

    with pytest.raises(ValidationError, match="不属于本知识库"):
        validate_generation(conn, gen)

    assert _status(conn, gen) == "failed"
    assert _count_chunks(conn, gen) == 0, "废掉的代次不该留着片段"


def test_missing_current_version_is_rejected(conn):
    """漏一份文档没人会发现，所以必须对账。"""
    ws, kb = _new_kb(conn, "miss")
    _, ver1 = _new_doc(conn, ws, kb, "miss1")
    _, _ver2 = _new_doc(conn, ws, kb, "miss2")  # 当前版本没有片段
    gen = _new_generation(conn, kb)
    _write_chunks(conn, gen, ver1, DOC_A)

    with pytest.raises(ValidationError, match="漏了 1 份文档"):
        validate_generation(conn, gen)


def test_deleted_document_is_not_required(conn):
    """已删文档按 AUTH-10 不该进新代次——它没有片段不算漏。"""
    ws, kb = _new_kb(conn, "del")
    _, ver = _new_doc(conn, ws, kb, "del1")
    doc2, _ = _new_doc(conn, ws, kb, "del2")
    with conn.cursor() as cur:
        cur.execute("UPDATE documents SET deleted_at = now() WHERE id = %s", (doc2,))

    gen = _new_generation(conn, kb)
    _write_chunks(conn, gen, ver, DOC_A)

    validate_generation(conn, gen)
    assert _status(conn, gen) == "ready"


@pytest.mark.parametrize("parse_status", ["failed", "pending", "parsing"])
def test_unparsed_version_is_not_required(conn, parse_status):
    """解析都没成功的版本不可能有片段，对账时不能算漏。"""
    ws, kb = _new_kb(conn, "fail")
    _, ver = _new_doc(conn, ws, kb, "fail1")
    _new_doc(conn, ws, kb, "fail2", parse_status=parse_status)

    gen = _new_generation(conn, kb)
    _write_chunks(conn, gen, ver, DOC_A)

    validate_generation(conn, gen)
    assert _status(conn, gen) == "ready"


def test_succeeded_spelling_counts_as_parsed(conn):
    """L8：parse_status 有两种写法，只认 ready 会让这种文档被误判成漏。"""
    ws, kb = _new_kb(conn, "succeeded")
    _, ver = _new_doc(conn, ws, kb, "s1")
    _new_doc(conn, ws, kb, "s2", parse_status="succeeded")

    gen = _new_generation(conn, kb)
    _write_chunks(conn, gen, ver, DOC_A)

    with pytest.raises(ValidationError, match="漏了 1 份文档"):
        validate_generation(conn, gen)


def test_old_version_is_not_required_to_be_current(conn):
    """doc 当前版本是 v2（有片段）时，v1 没片段不算漏 —— 对账只认当前版本。"""
    ws, kb = _new_kb(conn, "ver")
    doc, _v1 = _new_doc(conn, ws, kb, "ver", current=False)
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "INSERT INTO document_versions"
            " (document_id, source_id, content_sha256, version_no, parse_status)"
            " SELECT %s, source_id, %s, 2, 'ready' FROM document_versions"
            "  WHERE document_id = %s RETURNING id::text",
            (doc, uuid.uuid4().hex + uuid.uuid4().hex, doc),
        )
        v2 = cur.fetchone()[0]
        cur.execute(
            "UPDATE documents SET current_version_id = %s WHERE id = %s", (v2, doc)
        )

    gen = _new_generation(conn, kb)
    _write_chunks(conn, gen, v2, DOC_A)

    validate_generation(conn, gen)
    assert _status(conn, gen) == "ready"


# ---------------------------------------------------------------- 第四项：位置


def test_broken_json_position_is_rejected(conn):
    _, kb, gen, _ = _ready_generation_with_one_doc(conn, "json")
    _overwrite_position(conn, gen, "{char_start: 0")

    with pytest.raises(ValidationError, match="不是合法 JSON"):
        validate_generation(conn, gen)
    assert _status(conn, gen) == "failed"


def test_non_object_position_is_rejected(conn):
    _, kb, gen, _ = _ready_generation_with_one_doc(conn, "arr")
    _overwrite_position(conn, gen, "[0, 41]")

    with pytest.raises(ValidationError, match="JSON 对象"):
        validate_generation(conn, gen)


@pytest.mark.parametrize(
    "pos",
    [
        '{"char_start": "0", "char_end": 41}',
        '{"char_start": 0, "char_end": 41.5}',
        '{"char_start": true, "char_end": 41}',
        '{"char_end": 41}',
    ],
    ids=["str", "float", "bool", "missing"],
)
def test_non_integer_offset_is_rejected(conn, pos):
    """bool 单列一条：isinstance(True, int) 为真，不拦会溜过去。"""
    _, kb, gen, _ = _ready_generation_with_one_doc(conn, "int")
    _overwrite_position(conn, gen, pos)

    with pytest.raises(ValidationError, match="不是整数"):
        validate_generation(conn, gen)


@pytest.mark.parametrize(
    "pos",
    [
        '{"char_start": -1, "char_end": 41}',
        '{"char_start": 41, "char_end": 41}',
        '{"char_start": 50, "char_end": 10}',
    ],
    ids=["negative", "empty", "reversed"],
)
def test_illegal_range_is_rejected(conn, pos):
    _, kb, gen, _ = _ready_generation_with_one_doc(conn, "rng")
    _overwrite_position(conn, gen, pos)

    with pytest.raises(ValidationError, match="区间非法"):
        validate_generation(conn, gen)


def test_length_mismatch_is_rejected(conn):
    """只查 cs < ce 抓不到偏移漂移；长度恒等式才抓得到。

    切分层保证 content = text[cs:ce]，所以 ce - cs 必须等于 content 的长度。
    这里把区间整体后移一位：cs < ce 依然成立，引用却已经指错行。
    """
    _, kb, gen, _ = _ready_generation_with_one_doc(conn, "len")
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT source_position, char_length(content) FROM indexed_chunks"
            " WHERE generation_id = %s ORDER BY chunk_no LIMIT 1",
            (gen,),
        )
        raw, clen = cur.fetchone()
    pos = json.loads(raw)
    pos["char_start"] += 1
    pos["char_end"] += 1
    _overwrite_position(conn, gen, json.dumps(pos, ensure_ascii=False))

    with pytest.raises(ValidationError, match="区间长度"):
        validate_generation(conn, gen)


def test_sample_indices_are_distinct_and_in_range(conn):
    """等距抽样必须不重号、不越界——重号就等于只验了 3 片却以为验了 5 片。"""
    from app.services.index_migration import _sample_indices

    for total in range(1, 60):
        idx = _sample_indices(total, 5)
        assert len(idx) == min(5, total)
        assert len(set(idx)) == len(idx)
        assert idx[0] == 1 and idx[-1] == total
        assert all(1 <= i <= total for i in idx)


# ==============================================================================
# 三、validate 的状态面与提交权
# ==============================================================================


@pytest.mark.parametrize("status", ["ready", "active", "retired", "failed"])
def test_validate_rejects_non_building(conn, status):
    _, kb, gen, _ = _ready_generation_with_one_doc(conn, f"st-{status}")
    _set_status(conn, gen, status)

    with pytest.raises(GenerationStateError, match="只有 building"):
        validate_generation(conn, gen)

    assert _status(conn, gen) == status, "被拒绝时不能顺手改状态"


def test_validate_rejects_missing_generation(conn):
    with pytest.raises(LookupError, match="代次不存在"):
        validate_generation(conn, str(uuid.uuid4()))


def test_validate_rejects_bad_uuid(conn):
    with pytest.raises(ValueError, match="不是合法 UUID"):
        validate_generation(conn, "gen-1")


def test_validate_does_not_commit(conn):
    """状态要落库必须调用方 commit。

    本用例的数据全在未提交事务里，所以"没提交"表现为**另一条连接根本看不到这一行**。
    反过来说：只要函数内部偷偷 commit 了，这里就会看到 ready，用例立刻红。
    """
    _, kb, gen, _ = _ready_generation_with_one_doc(conn, "nocommit")
    validate_generation(conn, gen)

    with psycopg.connect(_dsn(), autocommit=True) as other, other.cursor() as cur:
        cur.execute("SELECT status FROM index_generations WHERE id = %s", (gen,))
        assert cur.fetchone() is None, "别的连接看到了未提交的代次，说明函数内提交了"


def test_failed_state_needs_caller_commit(conn):
    """校验不过 → 同事务内已是 failed、片段已清；回滚会把两样都撤销。

    用 SAVEPOINT 代替整段 rollback：整段回滚连夹具一起带走，就没法再断言"回来了"。
    保存点回滚与应用层 rollback 对这三张表的效果一样——提交权在调用方。
    """
    ws, kb = _new_kb(conn, "abandon")
    _, ver = _new_doc(conn, ws, kb, "abandon")
    gen = _new_generation(conn, kb)
    _write_chunks(conn, gen, ver, DOC_A)
    _overwrite_position(conn, gen, "not-json")

    with conn.cursor() as cur:
        cur.execute("SAVEPOINT before_validate")

    with pytest.raises(ValidationError):
        validate_generation(conn, gen)

    assert _status(conn, gen) == "failed"
    assert _count_chunks(conn, gen) == 0

    with conn.cursor() as cur:
        cur.execute("ROLLBACK TO SAVEPOINT before_validate")

    assert _status(conn, gen) == "building", "回滚后 failed 应该消失"
    assert _count_chunks(conn, gen) > 0, "回滚后片段应该回来"


# ==============================================================================
# 四、activate：ready → active，旧 active → retired
# ==============================================================================


def _kb_with_active_and_ready(conn, label: str):
    """G1 active（指针指向它）+ G2 ready，两份内容相同。"""
    ws, kb = _new_kb(conn, label)
    _, ver = _new_doc(conn, ws, kb, label)

    g1 = _new_generation(conn, kb, "active")
    _write_chunks(conn, g1, ver, DOC_A)
    _set_pointer(conn, kb, g1)

    g2 = _new_generation(conn, kb)
    _write_chunks(conn, g2, ver, DOC_A)
    validate_generation(conn, g2)

    return ws, kb, g1, g2


def test_activate_switches_everything(conn):
    _, kb, g1, g2 = _kb_with_active_and_ready(conn, "sw")

    activate_generation(conn, kb, g2)

    assert _status(conn, g1) == "retired"
    assert _status(conn, g2) == "active"
    assert _pointer(conn, kb) == g2

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM index_generations WHERE kb_id = %s AND status = 'active'",
            (kb,),
        )
        assert cur.fetchone()[0] == 1, "同一个 kb 只能有一代 active"


def test_activate_first_time_with_null_pointer(conn):
    """第一个代次上线时指针是 NULL，不该被当成"没有旧代次"而报错。"""
    ws, kb = _new_kb(conn, "first")
    _, ver = _new_doc(conn, ws, kb, "first")
    gen = _new_generation(conn, kb)
    _write_chunks(conn, gen, ver, DOC_A)
    validate_generation(conn, gen)

    activate_generation(conn, kb, gen)

    assert _status(conn, gen) == "active"
    assert _pointer(conn, kb) == gen


def test_activate_cleans_up_orphan_actives(conn):
    """历史脏数据（两代都是 active）要一次收干净，不能只退休指针指向的那个。"""
    _, kb, g1, g2 = _kb_with_active_and_ready(conn, "orphan")
    g3 = _new_generation(conn, kb, "active")  # 指针没指它，但状态是 active

    activate_generation(conn, kb, g2)

    assert _status(conn, g1) == "retired"
    assert _status(conn, g3) == "retired"
    assert _status(conn, g2) == "active"
    assert _pointer(conn, kb) == g2


def test_activate_rejects_foreign_generation(conn):
    """契约 B5：表上没有外键，"指针指向别的 kb 的代次"只能在这里拦。"""
    _, kb1 = _new_kb(conn, "fk1")
    ws2, kb2 = _new_kb(conn, "fk2")
    _, ver2 = _new_doc(conn, ws2, kb2, "fk2")

    g1 = _new_generation(conn, kb1, "active")
    _set_pointer(conn, kb1, g1)

    g2 = _new_generation(conn, kb2)
    _write_chunks(conn, g2, ver2, DOC_B)
    validate_generation(conn, g2)

    with pytest.raises(GenerationStateError, match="属于知识库"):
        activate_generation(conn, kb1, g2)

    assert _pointer(conn, kb1) == g1, "拒绝时指针一个字节都不能动"
    assert _status(conn, g2) == "ready"


@pytest.mark.parametrize("status", ["building", "failed", "retired", "active"])
def test_activate_rejects_non_ready(conn, status):
    _, kb, g1, g2 = _kb_with_active_and_ready(conn, f"nr-{status}")
    _set_status(conn, g2, status)

    with pytest.raises(GenerationStateError, match="只有 ready"):
        activate_generation(conn, kb, g2)

    assert _pointer(conn, kb) == g1
    assert _status(conn, g2) == status


def test_activate_twice_raises(conn):
    """重复激活第二次必须是"它已经是 active 了"，而不是悄悄再跑一遍。"""
    _, kb, _, g2 = _kb_with_active_and_ready(conn, "twice")
    activate_generation(conn, kb, g2)

    with pytest.raises(GenerationStateError, match="只有 ready"):
        activate_generation(conn, kb, g2)

    assert _pointer(conn, kb) == g2


def test_activate_rejects_missing_kb(conn):
    with pytest.raises(LookupError, match="知识库不存在"):
        activate_generation(conn, str(uuid.uuid4()), str(uuid.uuid4()))


def test_activate_rejects_missing_generation(conn):
    _, kb, g1, _ = _kb_with_active_and_ready(conn, "missgen")

    with pytest.raises(LookupError, match="代次不存在"):
        activate_generation(conn, kb, str(uuid.uuid4()))

    assert _pointer(conn, kb) == g1


def test_activate_rejects_deleted_kb(conn):
    _, kb, g1, g2 = _kb_with_active_and_ready(conn, "delkb")
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE knowledge_bases SET deleted_at = now() WHERE id = %s", (kb,)
        )

    with pytest.raises(GenerationStateError, match="已逻辑删除"):
        activate_generation(conn, kb, g2)

    assert _pointer(conn, kb) == g1


def test_activate_does_not_commit(conn):
    """切换要调用方 commit 才生效：另一条连接连这个 kb 都还看不到（全在未提交事务里）。"""
    _, kb, _, g2 = _kb_with_active_and_ready(conn, "nocommit2")
    activate_generation(conn, kb, g2)

    with psycopg.connect(_dsn(), autocommit=True) as other, other.cursor() as cur:
        cur.execute(
            "SELECT active_generation_id::text FROM knowledge_bases WHERE id = %s",
            (kb,),
        )
        assert cur.fetchone() is None, "别的连接看到了未提交的切换，说明函数内提交了"


def test_activate_is_all_or_nothing(conn):
    """三步 UPDATE 必须同生共死：用保存点回滚，指针与两个状态一起还原。

    用 SAVEPOINT 而非整段 rollback，是为了回滚之后还能继续断言——整段回滚会把
    夹具数据一起带走，"回来了没有"就无从验证。
    """
    _, kb, g1, g2 = _kb_with_active_and_ready(conn, "rb")

    with conn.cursor() as cur:
        cur.execute("SAVEPOINT before_activate")

    activate_generation(conn, kb, g2)
    assert _pointer(conn, kb) == g2

    with conn.cursor() as cur:
        cur.execute("ROLLBACK TO SAVEPOINT before_activate")

    assert _pointer(conn, kb) == g1
    assert _status(conn, g1) == "active"
    assert _status(conn, g2) == "ready"


# ==============================================================================
# 五、整条链路：build → validate → activate
# ==============================================================================


def test_full_chain_build_validate_activate(conn):
    """G1 在线上时建 G2：构建期间指针不动，验过才切，切完 G1 退休。"""
    ws, kb = _new_kb(conn, "chain")
    _, ver = _new_doc(conn, ws, kb, "chain")

    g1 = _new_generation(conn, kb, "active")
    n1 = _write_chunks(conn, g1, ver, DOC_A)
    _set_pointer(conn, kb, g1)

    g2 = start_generation(conn, kb, config_fingerprint(CFG))
    n2 = fill_generation(conn, g2, [(ver, DOC_A)], cfg=CFG)

    assert _status(conn, g2) == "building"
    assert _pointer(conn, kb) == g1, "构建期间指针一个字节都不动"
    assert n1 == n2, "同一份文本、同一套参数，两代片数必须一致"

    validate_generation(conn, g2)
    assert _status(conn, g2) == "ready"

    activate_generation(conn, kb, g2)
    assert _status(conn, g1) == "retired"
    assert _status(conn, g2) == "active"
    assert _pointer(conn, kb) == g2
