"""M3-03 后半之一：变更判定 decide() 的三态语义（T3-08）。

这里测的是"内容变没变"这个判定本身，不测写入、不测切分。

数据的来路
==========
**不复用 conftest 的 doc_a / ver_a。** 那套固定 UUID 的数据成员四的
AUTH-08 / AUTH-10、成员二的接口测试都依赖着，我往里面插版本会让他们的
断言漂移（版本号一变，`unchanged` 就可能命中我插的那条）。

所以每个用例自己造一条独立链路：
    workspaces → knowledge_bases → sources → documents → document_versions
全部发生在一个**未提交的事务**里，用例结束 `rollback()`。跑完库里不留痕，
也不需要清库、不需要固定 UUID。

`decide()` 是只读的，本来不必回滚；但造数据要写，所以回滚是为了造数据。
另外有一条用例专门断言"decide 自己一行都没写"。

前置条件：`docker compose up -d`。连不上时整组 skipped，不伪装成 passed。
"""

import os
from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import dict_row, tuple_row

from app.services.indexing import SUCCESS_PARSE_STATUSES, Decision, decide
from app.services.normalize import content_sha256

ROOT = Path(__file__).resolve().parent.parent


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
        pytest.skip(f"数据库不可用，decide 相关用例跳过：{type(exc).__name__}: {exc}")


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
    """连接设了 dict_row 的版本，用来验证 decide 不依赖调用方的 row_factory。"""
    c = _connect(row_factory=dict_row)
    try:
        yield c
    finally:
        c.rollback()
        c.close()


# ---------------------------------------------------------------- 造数据
#
# 两个 helper 都**自己开 cursor 并显式指定 tuple_row**，不接收外部的 cur。
# 原因很实在：下面有一条用例故意用 dict_row 连接，若 helper 依赖调用方
# 的 row_factory，取列就会 KeyError —— 第一版就是这么挂的。


# ⚠️ 红线边界说明（契约 §2 B1，交接①）
# ------------------------------------------------------------------------------
# 契约写的是"成员三**绝不自己插 documents 或 sources**"。下面两个 helper 确实
# 插了 documents / sources / document_versions —— 那是成员二的产出，不是我的。
#
# 为什么这不构成违约：它们是**测试替身，扮演 2A 准备前置条件**。
#   · 只活在未提交的事务里，用例结束 `rollback()`，产品路径永远走不到；
#   · decide() 需要一个已存在的 document_id 才能查版本表，不造就没法测；
#   · 库里跑完没有一条残留（已验证：workspaces 里没有 t-% 记录）。
#
# 但风险是真实存在的：**这些 SQL 一旦被复制进 app/ 就是违约**——会出现两套
# 文档 ID、两条来源记录，交接①当场断裂。所以：
#   1. 两个 helper 只在 tests/ 下，函数名前缀 `_`，不进 app/ 任何文件；
#   2. 造出来的对象一律打 `t-` 前缀，与真实数据一眼可辨；
#   3. 提交前若有人把这段搬进生产代码，请直接拒绝，改为要求 2A 提供接口。
# ------------------------------------------------------------------------------


def _new_document(conn, label: str, *, deleted: bool = False) -> tuple[str, str]:
    """【测试替身·扮演 2A】造一条最小文档链路，返回 (document_id, source_id)。

    `deleted=True` 时直接以已删除状态插入，避免再对 documents 做 UPDATE——
    少一次写成员二的表，少一分"顺手改别人数据"的口子。
    """
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "INSERT INTO workspaces (name) VALUES (%s) RETURNING id::text",
            (f"t-{label}",),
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
            "INSERT INTO documents (workspace_id, kb_id, logical_name, deleted_at)"
            " VALUES (%s, %s, %s, %s::timestamptz) RETURNING id::text",
            (ws, kb, f"doc-{label}", _now() if deleted else None),
        )
        return cur.fetchone()[0], src


def _now():
    return datetime.now(timezone.utc)


def _add_version(conn, doc: str, src: str, sha: str, no: int, status: str = "ready") -> str:
    """【测试替身·扮演 2A】插一个版本行。真实链路里 version_no 与 parse_status 都由 2A 决定。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "INSERT INTO document_versions"
            " (document_id, source_id, content_sha256, version_no, parse_status)"
            " VALUES (%s, %s, %s, %s, %s) RETURNING id::text",
            (doc, src, sha, no, status),
        )
        return cur.fetchone()[0]


SHA_A = content_sha256("# 制度\n住宿上限 500 元。")
SHA_B = content_sha256("# 制度\n住宿上限 600 元。")


# ---------------------------------------------------------------- 三态


def test_new_when_document_has_no_versions(conn):
    """一条版本都没有 → new，且 next_version_no 必须是 1。"""
    doc, _ = _new_document(conn, "new")

    d = decide(conn, doc, SHA_A)

    assert d.status == "new"
    assert d.version_id is None
    assert d.version_no is None
    assert d.next_version_no == 1, "首次导入必须从 v1 开始，否则 version_no 有空档"
    assert d.is_settled is False


def test_unchanged_hits_existing_version(conn):
    """同内容再来一次 → unchanged，并回传命中的 version_id。"""
    doc, src = _new_document(conn, "same")
    ver = _add_version(conn, doc, src, SHA_A, 1)

    d = decide(conn, doc, SHA_A)

    assert d.status == "unchanged"
    assert d.version_id == ver, "2A 要拿这个 id 直接返回，不能给他 None"
    assert d.version_no == 1


def test_updated_when_content_differs(conn):
    """内容变了 → updated，version_no 指当前最大号，next 指向新号。"""
    doc, src = _new_document(conn, "diff")
    _add_version(conn, doc, src, SHA_A, 1)

    d = decide(conn, doc, SHA_B)

    assert d.status == "updated"
    assert d.version_id is None, "新版本还没建，此时给 id 会让人以为是在旧版本上改"
    assert d.version_no == 1
    assert d.next_version_no == 2


def test_updated_after_failed_version(conn):
    """失败版本也占着版本号：新版本号必须跳过它，否则撞唯一键。"""
    doc, src = _new_document(conn, "failed-gap")
    _add_version(conn, doc, src, SHA_A, 1)
    _add_version(conn, doc, src, content_sha256("另一个内容"), 2, status="failed")

    d = decide(conn, doc, SHA_B)

    assert d.status == "updated"
    assert d.version_no == 2
    assert d.next_version_no == 3, "插 v2 会撞 UNIQUE(document_id, version_no)"


def test_updated_uses_max_version_no_not_row_count(conn):
    """最大版本号不能用"行数"代替，必须真的取 max(version_no)。

    这条用例是被变异测试逼出来的。第一版我造的是 v1+v2 两条，那时
    `len(rows) == max(version_no) == 2`，把实现换成 `len(rows)` 照样全绿——
    断言根本没有区分力。

    当前数据里版本号确实总是连续的（所以两种写法等价），但只要以后出现这两种
    情况就会分叉，而症状是插入时撞 UNIQUE(document_id, version_no)，很难查：
      · version_no 改成用 sequence 生成（并发下更稳，号会跳）
      · 历史版本被清理过
    所以这里造一个跳号数据（只有 v5），让实现不再依赖"号一定连续"这个假设。
    """
    doc, src = _new_document(conn, "jump")
    _add_version(conn, doc, src, SHA_A, 5)

    d = decide(conn, doc, SHA_B)

    assert d.status == "updated"
    assert d.version_no == 5, "只有一行但号是 5；取行数会得到 1，插 v2 就撞键"
    assert d.next_version_no == 6


# ---------------------------------------------------------------- 命中历史版本


def test_unchanged_matches_older_version_not_only_latest(conn):
    """内容回到旧版本 → 命中旧版本，不是拿最新版本去比。

    这是最容易写错的一条：只比 current_version 的实现在这条用例上会返回
    updated，于是同一份内容被建成 v3，库里出现两份可检索内容。
    """
    doc, src = _new_document(conn, "rollback")
    v1 = _add_version(conn, doc, src, SHA_A, 1)
    v2 = _add_version(conn, doc, src, SHA_B, 2)

    d = decide(conn, doc, SHA_A)  # 用户把内容改回 v1 的版本

    assert d.status == "unchanged"
    assert d.version_id == v1
    assert d.version_no == 1
    assert d.version_id != v2


# ---------------------------------------------------------------- 状态与 is_settled


@pytest.mark.parametrize("status", ["ready", "succeeded"])
def test_success_status_is_settled(conn, status):
    """两套成功状态写法都要认。只认一个会把已索引的内容判成没索引过。"""
    doc, src = _new_document(conn, f"ok-{status}")
    _add_version(conn, doc, src, SHA_A, 1, status=status)

    assert decide(conn, doc, SHA_A).is_settled is True


@pytest.mark.parametrize("status", ["failed", "pending", "running"])
def test_non_success_status_still_unchanged_but_not_settled(conn, status):
    """上次没成功 → 仍然是 unchanged（内容确实见过），但 is_settled 为假。

    关键点：不能因为"上次失败了"就判成 updated。那样会为同一份内容建第二个
    版本，直接违反 AC-03「库里只有一份可检索内容」。
    正确做法是 2A 复用这个 version_id 重跑处理，版本号不增。
    """
    doc, src = _new_document(conn, f"bad-{status}")
    ver = _add_version(conn, doc, src, SHA_A, 1, status=status)

    d = decide(conn, doc, SHA_A)

    assert d.status == "unchanged", f"{status} 也应判 unchanged，否则会重复建版本"
    assert d.version_id == ver
    assert d.parse_status == status
    assert d.is_settled is False
    assert d.next_version_no == 2  # 若 2A 非要建新版本，至少号是对的


def test_success_statuses_include_both_spellings():
    """把这条约定钉在测试里：两套写法都在集合里，改动会立刻被发现。"""
    assert "ready" in SUCCESS_PARSE_STATUSES
    assert "succeeded" in SUCCESS_PARSE_STATUSES


# ---------------------------------------------------------------- 入参校验


def test_hash_is_case_insensitive(conn):
    """大写哈希不该被判成 updated —— 那会静默多建一个版本。"""
    doc, src = _new_document(conn, "case")
    _add_version(conn, doc, src, SHA_A, 1)

    assert decide(conn, doc, SHA_A.upper()).status == "unchanged"


def test_hash_is_stripped(conn):
    """从配置/表单带回来的哈希常带空白。"""
    doc, src = _new_document(conn, "strip")
    _add_version(conn, doc, src, SHA_A, 1)

    assert decide(conn, doc, f"  {SHA_A}\n").status == "unchanged"


@pytest.mark.parametrize(
    "bad",
    ["", "abc", SHA_A[:-1], SHA_A + "0", "z" * 64],
    ids=["empty", "short", "63位", "65位", "非hex"],
)
def test_invalid_hash_raises(conn, bad):
    """格式不对必须立刻炸，不能"没匹配上"然后安静地多建一个版本。"""
    doc, _ = _new_document(conn, "bad-hash")

    with pytest.raises(ValueError):
        decide(conn, doc, bad)


def test_non_str_hash_raises(conn):
    doc, _ = _new_document(conn, "type")

    with pytest.raises(TypeError):
        decide(conn, doc, b"a" * 64)


# ---------------------------------------------------------------- 副作用与兼容性


def test_decide_writes_nothing(conn):
    """判定是只读的：调用前后 document_versions 行数必须一致。"""
    doc, src = _new_document(conn, "readonly")
    _add_version(conn, doc, src, SHA_A, 1)
    _add_version(conn, doc, src, SHA_B, 2)

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT count(*) FROM document_versions")
        before = cur.fetchone()[0]

    decide(conn, doc, SHA_A)
    decide(conn, doc, content_sha256("新内容"))

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute("SELECT count(*) FROM document_versions")
        after = cur.fetchone()[0]

    assert after == before


def test_works_when_caller_uses_dict_row(dict_conn):
    """调用方可能把 row_factory 设成 dict_row，decide 不能因此炸。

    这条不是假想：成员四写检索时很可能给连接换成 dict_row，那时按位置取列
    会 KeyError。decide 内部显式声明 tuple_row 就是为了这个。
    """
    doc, src = _new_document(dict_conn, "dictrow")
    _add_version(dict_conn, doc, src, SHA_A, 1)

    assert decide(dict_conn, doc, SHA_A).status == "unchanged"


def test_deleted_document_is_still_judged(conn):
    """已逻辑删除的文档也照常判定——这是已知限制，不是遗漏。

    删除语义归 2A：由他决定"已删除的文档能否重新导入"。判定里掺一脚会造出
    两套删除口径。这条用例把当前行为固定下来，等 04 Q2/Q13 定了再改。
    """
    doc, src = _new_document(conn, "deleted", deleted=True)
    _add_version(conn, doc, src, SHA_A, 1)

    assert decide(conn, doc, SHA_A).status == "unchanged"


# ---------------------------------------------------------------- 返回值形状


def test_decision_is_frozen():
    """判定结果是不可变的：2A 拿到后不该改它，改了也不该影响别人。"""
    d = Decision(status="new")
    with pytest.raises(FrozenInstanceError):
        d.status = "updated"  # type: ignore[misc]
