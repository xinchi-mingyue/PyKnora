"""M3-03 后半之二：片段写入 index_version() 的幂等与守卫（T3-10）。

这里测的是"写进 indexed_chunks 这件事对不对"，不测判定、不测切分算法本身。
切分与位置恒等式已经在 tests/test_chunking.py 里被 31 条用例锁住，这里只验
**落库之后**还成立：从库里读回来的 content 与 source_position，仍能拼回原文。

数据的来路
==========
**不复用 conftest 的 doc_a / ver_a / gen_a。** 那套固定 UUID 被成员四的
AUTH-08/10、成员二的接口测试依赖着，我往 indexed_chunks 里插片段会让他们的
检索条数漂移（AUTH-10 断言的可能就是"搜不到/搜得到"）。

所以每个用例自己造一条独立链路：
    workspaces → knowledge_bases → index_generations
                → sources → documents → document_versions
全部发生在一个**未提交的事务**里，用例结束 rollback()。跑完库里不留痕。

⚠️ 红线边界：下面 _new_* 三个 helper 确实插了 documents / sources /
document_versions —— 那是 2A 的产出。它们是**测试替身，扮演 2A 准备前置条件**：
只活在未提交事务里、函数名带 `_`、不进 app/、对象名一律 `t-` 前缀。
一旦这些 SQL 被复制进 app/ 就是违约（两套文档 ID，交接①当场断裂）。

前置条件：`docker compose up -d`。连不上时整组 skipped，不伪装成 passed。
"""

import json
import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg import errors
from psycopg.rows import dict_row, tuple_row

from app.services import indexing
from app.services.chunking import Chunk, split
from app.services.indexing import DEFAULT_CHUNK_CFG, IndexWriteError, index_version
from app.services.parsing import EmptyDocument, UnsupportedFormat, parse_text

ROOT = Path(__file__).resolve().parent.parent

# 一份有标题、有正文的小制度。section 会取到「1. 适用范围」这类真实标题。
DOC_TEXT = """# 差旅报销制度

## 1. 适用范围

本制度适用于公司全体员工的国内出差报销。员工出差住宿上限为每晚 500 元。

## 2. 报销流程

员工应在出差结束后十个工作日内提交报销单，逾期需部门负责人签字确认。
"""

# 无标题文本：用来证明 source_position.section 为 None 时存的是 JSON null。
PLAIN_TEXT = "员工出差住宿上限为每晚 500 元。员工应在出差结束后十个工作日内提交报销单。"

# 长文本：30 节，每节独成一片，用来做"20 片以上逐片回原文比对"。
LONG_TEXT = "# 制度\n\n" + "\n\n".join(
    f"## 第 {i} 条\n\n员工出差住宿上限为每晚 500 元。住宿费凭发票报销。"
    for i in range(1, 31)
)

# 单节、无内部标题、约 1000 字：只有这样 max_chars 才有机会起作用。
# （LONG_TEXT 那 30 节每节都比 60 字短，窗口缩到 60 也照样一节一片，
#   用它测 cfg 会得到"改参数没变化"的假结论。）
LONG_PARA = "# 住宿标准\n\n" + "员工出差住宿上限为每晚 500 元，住宿费凭发票报销。" * 40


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
        pytest.skip(f"数据库不可用，写入相关用例跳过：{type(exc).__name__}: {exc}")


@pytest.fixture
def conn():
    """一个未提交的连接：用例结束整体回滚。"""
    c = _connect()
    try:
        yield c
    finally:
        c.rollback()
        c.close()


@pytest.fixture
def dict_conn():
    """连接设了 dict_row 的版本，用来验证写入不依赖调用方的 row_factory。"""
    c = _connect(row_factory=dict_row)
    try:
        yield c
    finally:
        c.rollback()
        c.close()


# ---------------------------------------------------------------- 造数据
# ⚠️ 三个 helper 都是【测试替身·扮演 2A】，理由见文件头"红线边界"。

_WS_SEQ = 0


def _new_document(conn, label: str) -> tuple[str, str, str]:
    """造一条最小文档链路，返回 (kb_id, source_id, document_id)。

    每次都新建 workspace：`workspaces.name` 上没有唯一约束，但换个名字能让
    psql 里一眼看出哪条是测试残留（配合 rollback，本来也不该有残留）。
    """
    global _WS_SEQ
    _WS_SEQ += 1

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "INSERT INTO workspaces (name) VALUES (%s) RETURNING id::text",
            (f"t-{label}-{_WS_SEQ}",),
        )
        ws = cur.fetchone()[0]
        cur.execute(
            "INSERT INTO knowledge_bases (workspace_id, name)"
            " VALUES (%s, %s) RETURNING id::text",
            (ws, f"kb-{label}"),
        )
        kb = cur.fetchone()[0]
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

    return kb, src, doc


def _new_generation(
    conn,
    kb: str,
    no: int = 1,
    *,
    status: str = "active",
    fingerprint: str = "cfg-default",
) -> str:
    """【测试替身·扮演代次脚本】插一代索引。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "INSERT INTO index_generations"
            " (kb_id, generation_no, config_fingerprint, status)"
            " VALUES (%s, %s, %s, %s) RETURNING id::text",
            (kb, no, fingerprint, status),
        )
        return cur.fetchone()[0]


def _new_version(conn, doc: str, src: str, no: int = 1, status: str = "pending") -> str:
    """【测试替身·扮演 2A】插一个版本行。version_no / parse_status 真实链路里由 2A 定。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "INSERT INTO document_versions"
            " (document_id, source_id, content_sha256, version_no, parse_status)"
            " VALUES (%s, %s, %s, %s, %s) RETURNING id::text",
            (doc, src, uuid.uuid4().hex + uuid.uuid4().hex, no, status),
        )
        return cur.fetchone()[0]


def _count(conn, gen: str, ver: str) -> int:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks"
            " WHERE generation_id = %s AND document_version_id = %s",
            (gen, ver),
        )
        return cur.fetchone()[0]


def _setup(conn, label: str, gen_no: int = 1):
    """一条现成的 (kb, gen, ver) 三元组。"""
    kb, src, doc = _new_document(conn, label)
    gen = _new_generation(conn, kb, gen_no)
    ver = _new_version(conn, doc, src)
    return gen, ver


# ---------------------------------------------------------------- 基本写入


def test_first_index_writes_every_chunk(conn):
    """第一次写入：行数 = 切分片数，且库里确实有这么多行。"""
    gen, ver = _setup(conn, "basic")

    written = index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=DOC_TEXT,
        filename="policy.md",
        cfg=DEFAULT_CHUNK_CFG,
    )

    expected = len(split(parse_text(DOC_TEXT, "policy.md"), DOC_TEXT))
    assert written == expected
    assert written >= 2, "这份样本至少该切成两片，否则下面的幂等断言没有意义"
    assert _count(conn, gen, ver) == written


def test_positions_survive_the_round_trip(conn):
    """从库里读回来的 content + source_position，仍能切回原文。

    这是"位置可信"的最终证据：数据落库、再读出、json.loads 之后依然
    text[char_start:char_end] == content。中间任何一步走样（比如把
    source_position 存成了 str(dict) 而不是 JSON），这条会立刻红。
    """
    gen, ver = _setup(conn, "roundtrip")
    index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=DOC_TEXT,
        filename="policy.md",
        cfg=DEFAULT_CHUNK_CFG,
    )

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT chunk_no, content, source_position FROM indexed_chunks"
            " WHERE generation_id = %s AND document_version_id = %s"
            " ORDER BY chunk_no",
            (gen, ver),
        )
        rows = cur.fetchall()

    assert [r[0] for r in rows] == list(range(1, len(rows) + 1)), "片号必须从 1 连续"

    for chunk_no, content, position in rows:
        pos = json.loads(position)
        assert DOC_TEXT[pos["char_start"] : pos["char_end"]] == content, (
            f"第 {chunk_no} 片按位置切回原文对不上"
        )


def test_twenty_chunks_round_trip(conn):
    """20 片以上逐片回原文比对——完成判据里那条"任取 20 个片段"。

    样本太小时这条判据是空过的（三片里"抽样 20"只能全中），所以专门造一份
    30 节的长文本。
    """
    gen, ver = _setup(conn, "long")
    written = index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=LONG_TEXT,
        filename="long.md",
        cfg=DEFAULT_CHUNK_CFG,
    )
    assert written >= 20, f"长文本应切出 20 片以上，实际 {written}"

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT chunk_no, content, source_position FROM indexed_chunks"
            " WHERE generation_id = %s AND document_version_id = %s"
            " ORDER BY chunk_no",
            (gen, ver),
        )
        rows = cur.fetchall()

    checked = 0
    for chunk_no, content, position in rows:
        pos = json.loads(position)
        assert LONG_TEXT[pos["char_start"] : pos["char_end"]] == content, (
            f"第 {chunk_no} 片按位置切回原文对不上"
        )
        checked += 1
    assert checked >= 20


def test_source_position_is_json_not_python_repr(conn):
    """source_position 列是 TEXT，存进去的必须是 JSON。

    存成 str(dict) 会得到单引号 + None，json.loads 直接炸；而且列名虽叫
    position，读的人第一反应一定是 json.loads。格式在这里钉死。
    """
    gen, ver = _setup(conn, "json")
    index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=DOC_TEXT,
        filename="policy.md",
        cfg=DEFAULT_CHUNK_CFG,
    )

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT source_position FROM indexed_chunks"
            " WHERE generation_id = %s ORDER BY chunk_no LIMIT 1",
            (gen,),
        )
        raw = cur.fetchone()[0]

    pos = json.loads(raw)
    assert set(pos) == {"char_start", "char_end", "section"}
    assert isinstance(pos["char_start"], int)
    assert isinstance(pos["char_end"], int)
    assert pos["section"], "这份样本有标题，section 不该是空的"


def test_section_none_is_stored_as_json_null(conn):
    """没有标题的文本：section 存 JSON null，不存空字符串。

    空串会让"不属于任何章节"和"章节名恰好为空"混成一种语义，下游没法区分。
    """
    gen, ver = _setup(conn, "nosection")
    index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=PLAIN_TEXT,
        filename="plain.txt",
        cfg=DEFAULT_CHUNK_CFG,
    )

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT source_position FROM indexed_chunks WHERE generation_id = %s",
            (gen,),
        )
        pos = json.loads(cur.fetchone()[0])

    assert pos["section"] is None
    assert '"section": null' in json.dumps(pos)


# ---------------------------------------------------------------- 幂等


def test_second_call_returns_zero_and_writes_nothing(conn):
    """同一 (代次, 版本, 文本) 连写两次：第二次 0 行，表内行数不变。

    这就是 AC-03 在写入侧的物证。0 行不是失败——骨架里"为 0 则抛"那句
    与这条判据互斥，已按"只判切分为空"改口径。
    """
    gen, ver = _setup(conn, "idempotent")

    first = index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=DOC_TEXT,
        filename="policy.md",
        cfg=DEFAULT_CHUNK_CFG,
    )
    second = index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=DOC_TEXT,
        filename="policy.md",
        cfg=DEFAULT_CHUNK_CFG,
    )

    assert first > 0
    assert second == 0, "重复写必须是 0 行，不能抛、也不能再写一遍"
    assert _count(conn, gen, ver) == first


def test_idempotency_boundary_is_generation_not_version(conn):
    """幂等边界是 (代次, 版本)：同一版本在 G2 里必须能再写一份。

    如果幂等键写成 (document_version_id, chunk_no)，G2 建的时候会一片都写不进去，
    代次切换当场变成空索引——而且返回 0 行，看起来"成功"。
    """
    kb, src, doc = _new_document(conn, "two-gen")
    g1 = _new_generation(conn, kb, 1, status="active", fingerprint="cfg-a")
    g2 = _new_generation(conn, kb, 2, status="building", fingerprint="cfg-b")
    ver = _new_version(conn, doc, src)

    n1 = index_version(
        conn,
        generation_id=g1,
        document_version_id=ver,
        parsed_text=DOC_TEXT,
        filename="policy.md",
        cfg=DEFAULT_CHUNK_CFG,
    )
    n2 = index_version(
        conn,
        generation_id=g2,
        document_version_id=ver,
        parsed_text=DOC_TEXT,
        filename="policy.md",
        cfg=DEFAULT_CHUNK_CFG,
    )

    assert n1 > 0
    assert n2 == n1, "换一代就是重新写一份，不该被判成重复"
    assert _count(conn, g1, ver) == n1
    assert _count(conn, g2, ver) == n2


def test_writes_into_building_generation(conn):
    """G2 构建期的 status='building' 必须允许写入——这是它的主要用途。"""
    gen, ver = _setup(conn, "building")
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE index_generations SET status = 'building' WHERE id = %s", (gen,)
        )

    assert (
        index_version(
            conn,
            generation_id=gen,
            document_version_id=ver,
            parsed_text=DOC_TEXT,
            filename="policy.md",
            cfg=DEFAULT_CHUNK_CFG,
        )
        > 0
    )


# ---------------------------------------------------------------- cfg


def test_cfg_override_actually_changes_chunking(conn):
    """max_chars 调小 → 片数变多。证明 cfg 真的被用上了，不是摆设。"""
    kb, src, doc = _new_document(conn, "cfg")
    g1 = _new_generation(conn, kb, 1, fingerprint="cfg-400")
    g2 = _new_generation(conn, kb, 2, status="building", fingerprint="cfg-60")
    ver = _new_version(conn, doc, src)

    wide = index_version(
        conn,
        generation_id=g1,
        document_version_id=ver,
        parsed_text=LONG_PARA,
        filename="long.md",
        cfg={"max_chars": 400, "overlap": 50, "min_chars": 80},
    )
    narrow = index_version(
        conn,
        generation_id=g2,
        document_version_id=ver,
        parsed_text=LONG_PARA,
        filename="long.md",
        cfg={"max_chars": 60, "overlap": 10, "min_chars": 20},
    )

    assert narrow > wide, "窗口从 400 缩到 60，片数必须增加"


def test_cfg_missing_keys_fall_back_to_defaults(conn):
    """只传一个键，其余回落默认值：片数与"三个键都显式传默认值"完全一致。"""
    gen, ver = _setup(conn, "partial")
    only_max = index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=LONG_TEXT,
        filename="long.md",
        cfg={"max_chars": DEFAULT_CHUNK_CFG["max_chars"]},
    )

    kb2, src2, doc2 = _new_document(conn, "partial-full")
    gen2 = _new_generation(conn, kb2, 1)
    ver2 = _new_version(conn, doc2, src2)
    full = index_version(
        conn,
        generation_id=gen2,
        document_version_id=ver2,
        parsed_text=LONG_TEXT,
        filename="long.md",
        cfg=DEFAULT_CHUNK_CFG,
    )

    assert only_max == full


def test_cfg_unknown_keys_are_ignored(conn):
    """cfg 里带 embedding_model 这类与切分无关的键，不能报错。

    config_fingerprint 对整个 dict 做哈希，同一份 cfg 里本来就混着两类键；
    为了切分去拒绝它们，调用方就得拆 dict，拆漏一项就会出现"指纹说规则变了、
    实际切分没变"。代价是键名拼错不报错——已记 02 文档 L9。
    """
    gen, ver = _setup(conn, "extra-keys")

    n = index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=DOC_TEXT,
        filename="policy.md",
        cfg={**DEFAULT_CHUNK_CFG, "embedding_model": "bge-m3", "schema_version": 2},
    )

    expected = len(split(parse_text(DOC_TEXT, "policy.md"), DOC_TEXT))
    assert n == expected


@pytest.mark.parametrize("bad", [True, False, "400", 400.0, None], ids=str)
def test_cfg_non_int_value_raises(conn, bad):
    """bool 是 int 的子类：cfg={"overlap": True} 若不拦，True 会当 1 用。"""
    gen, ver = _setup(conn, "bad-cfg")

    with pytest.raises(TypeError):
        index_version(
            conn,
            generation_id=gen,
            document_version_id=ver,
            parsed_text=DOC_TEXT,
            filename="policy.md",
            cfg={"max_chars": bad},
        )


def test_cfg_not_mapping_raises(conn):
    gen, ver = _setup(conn, "cfg-type")
    with pytest.raises(TypeError):
        index_version(
            conn,
            generation_id=gen,
            document_version_id=ver,
            parsed_text=DOC_TEXT,
            filename="policy.md",
            cfg=[("max_chars", 400)],  # type: ignore[arg-type]
        )


# ---------------------------------------------------------------- 空与守卫


def test_empty_text_raises_and_writes_nothing(conn):
    """空文本 → 抛，且表内零新增。不能出现"成功但零片段"。"""
    gen, ver = _setup(conn, "empty")

    with pytest.raises(EmptyDocument):
        index_version(
            conn,
            generation_id=gen,
            document_version_id=ver,
            parsed_text="",
            filename="empty.md",
            cfg=DEFAULT_CHUNK_CFG,
        )

    assert _count(conn, gen, ver) == 0


def test_whitespace_only_text_raises(conn):
    """纯空白也算空。用户传一个只含换行的文件是常事。"""
    gen, ver = _setup(conn, "blank")

    with pytest.raises(EmptyDocument):
        index_version(
            conn,
            generation_id=gen,
            document_version_id=ver,
            parsed_text="   \n\n\t\n  ",
            filename="blank.txt",
            cfg=DEFAULT_CHUNK_CFG,
        )

    assert _count(conn, gen, ver) == 0


def test_unsupported_format_raises(conn):
    """不支持的格式必须在解析层就抛，不能写出一堆乱码片段。

    PDF / DOCX / HTML 现已支持（走 extract.py），这里改用 .doc —— 它是
    Word 97-2003 二进制，提取层也读不了，属于真正的不支持。
    """
    gen, ver = _setup(conn, "doc")

    with pytest.raises(UnsupportedFormat):
        index_version(
            conn,
            generation_id=gen,
            document_version_id=ver,
            parsed_text=DOC_TEXT,
            filename="policy.doc",
            cfg=DEFAULT_CHUNK_CFG,
        )

    assert _count(conn, gen, ver) == 0


def test_non_str_text_raises_clear_type_error(conn):
    gen, ver = _setup(conn, "bytes")
    with pytest.raises(TypeError):
        index_version(
            conn,
            generation_id=gen,
            document_version_id=ver,
            parsed_text=DOC_TEXT.encode(),
            filename="policy.md",
            cfg=DEFAULT_CHUNK_CFG,
        )


def test_zero_chunks_raises(conn, monkeypatch):
    """切分一片都没出来 → IndexWriteError，且一行都不写。

    这条守的是"接口返回成功、库里查不到"。真实链路上 parse_text 先抛
    EmptyDocument，所以这里用故障注入直接把 split 换成返回空列表，
    证明守卫本身不是摆设（换成 pass 的实现这条会红）。
    """
    gen, ver = _setup(conn, "zero-chunk")
    monkeypatch.setattr(indexing, "split", lambda *a, **k: [])

    with pytest.raises(IndexWriteError, match="切分结果为空"):
        index_version(
            conn,
            generation_id=gen,
            document_version_id=ver,
            parsed_text=DOC_TEXT,
            filename="policy.md",
            cfg=DEFAULT_CHUNK_CFG,
        )

    assert _count(conn, gen, ver) == 0


@pytest.mark.parametrize(
    "numbers", [(1, 2, 2, 3), (1, 2, 4), (0, 1, 2), (2, 1)], ids=str
)
def test_bad_chunk_numbers_raise_before_writing(conn, monkeypatch, numbers):
    """片号重复/跳号 → 写之前就抛，一行都不落。

    为什么必须在写之前拦：ON CONFLICT DO NOTHING 遇到重复 chunk_no 会把后来
    那条静默丢掉，只是行数少一条，库里永久缺一段内容，没人会发现。
    """
    gen, ver = _setup(conn, f"badnum-{len(numbers)}")
    monkeypatch.setattr(
        indexing,
        "split",
        lambda *a, **k: [
            Chunk(chunk_no=n, content=f"片{n}", char_start=0, char_end=2, section=None)
            for n in numbers
        ],
    )

    with pytest.raises(IndexWriteError, match="chunk_no"):
        index_version(
            conn,
            generation_id=gen,
            document_version_id=ver,
            parsed_text=DOC_TEXT,
            filename="policy.md",
            cfg=DEFAULT_CHUNK_CFG,
        )

    assert _count(conn, gen, ver) == 0


# ---------------------------------------------------------------- 入参与外键


@pytest.mark.parametrize("field", ["generation_id", "document_version_id"])
@pytest.mark.parametrize("bad", ["", "v1", "gen-g2", "not-a-uuid", "1-2-3-4-5"])
def test_bad_uuid_raises_value_error(conn, field, bad):
    """把测试标签当 ID 传进来，本地就报清楚是哪个参数，不等 PG 的模糊报错。"""
    gen, ver = _setup(conn, "bad-uuid")
    kwargs = {
        "generation_id": gen,
        "document_version_id": ver,
        "parsed_text": DOC_TEXT,
        "filename": "policy.md",
        "cfg": DEFAULT_CHUNK_CFG,
    }
    kwargs[field] = bad

    with pytest.raises(ValueError, match=field):
        index_version(conn, **kwargs)


def test_unknown_generation_id_violates_foreign_key(conn):
    """ID 格式合法但库里没有 → 外键拦。不自己先 SELECT 验证存在性。

    自建校验是 TOCTOU：验证完到插入之间那一行还能被别人删掉，白多一个往返。
    """
    _, ver = _setup(conn, "fk")

    with pytest.raises(errors.ForeignKeyViolation):
        index_version(
            conn,
            generation_id=str(uuid.uuid4()),
            document_version_id=ver,
            parsed_text=DOC_TEXT,
            filename="policy.md",
            cfg=DEFAULT_CHUNK_CFG,
        )


def test_works_when_caller_uses_dict_row(dict_conn):
    """调用方可能把 row_factory 设成 dict_row，写入不能因此炸。

    这条不是假想：成员四写检索时很可能给连接换 dict_row。写入不 fetch，
    但 cursor 继承连接的 row_factory，历史上已经因为同样的原因挂过一次
    （test_decide 的 helper）。
    """
    gen, ver = _setup(dict_conn, "dictrow")

    written = index_version(
        dict_conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=DOC_TEXT,
        filename="policy.md",
        cfg=DEFAULT_CHUNK_CFG,
    )

    assert written > 0


def test_writes_nothing_but_chunks(conn):
    """本函数只动 indexed_chunks：版本表、代次表、文档表行数都不变。

    这是"不写 parse_status、不动指针"的机器可验证版本。
    """
    gen, ver = _setup(conn, "only-chunks")

    def snapshot():
        with conn.cursor(row_factory=tuple_row) as cur:
            cur.execute(
                "SELECT (SELECT count(*) FROM document_versions),"
                "       (SELECT count(*) FROM index_generations),"
                "       (SELECT count(*) FROM documents),"
                "       (SELECT count(*) FROM knowledge_bases)"
            )
            return cur.fetchone()

    before = snapshot()
    index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=DOC_TEXT,
        filename="policy.md",
        cfg=DEFAULT_CHUNK_CFG,
    )
    assert snapshot() == before


def test_no_commit_until_caller_commits(conn):
    """本函数不提交：另开一条连接看，行数仍是 0。

    这是硬约定 B 的唯一机器证据。"我以为 with conn.transaction() 就等于提交"
    这个坑已经踩过一次，用一条独立连接把它钉住。
    """
    gen, ver = _setup(conn, "nocommit")
    index_version(
        conn,
        generation_id=gen,
        document_version_id=ver,
        parsed_text=DOC_TEXT,
        filename="policy.md",
        cfg=DEFAULT_CHUNK_CFG,
    )

    other = _connect()
    try:
        with other.cursor(row_factory=tuple_row) as cur:
            cur.execute(
                "SELECT count(*) FROM indexed_chunks"
                " WHERE generation_id = %s AND document_version_id = %s",
                (gen, ver),
            )
            assert cur.fetchone()[0] == 0, "另一条连接不该看见未提交的片段"
    finally:
        other.close()
