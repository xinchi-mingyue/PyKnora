"""AUTH-11：切换 G1→G2 后，用旧代次读受限文档必须被拒。

================================================================================
这条用例到底在测什么（一句话）
================================================================================
"回滚不是免死金牌" —— 旧代次（G1 / retired 状态）不能因为"它是旧的"就绕过
权限与删除标记。它防的是三种很自然的错误实现：

1. 检索只按 active_generation_id 过滤，却忘了 join documents.deleted_at
   → 回滚到 G1 后，已删文档的片段又出现在结果里（AUTH-10 是同一漏洞的另一个入口）
2. 打开引用时只校验 cid 存在，不重新判权
   → 用户被撤权后，手里的旧链接仍能读到原文
3. 把"代次已 retired"当成"已失效"，从而跳过了权限检查
   → retired 只表示"不是当前代次"，不表示"无权读取"

================================================================================
本文件分三层交付，只有第一层今天能跑（2026-12-02 实测）
================================================================================
| 层 | 内容 | 状态 |
|---|---|---|
| 数据层 | 旧代次的数据是否构成旁路（四组断言） | 真跑 |
| HTTP 层 | 状态码 + 响应体 + 日志三件套 | SKIPPED（依赖未就绪） |
| 护栏 | 不存在"按代次直读"的旁路入口 | 跑，但今天恒真 |

HTTP 层为什么跳过——实测三条：
  · `app.openapi()["paths"] == ["/health"]`，业务端点数为 0
  · `app/auth/policy.py:require()` 是桩：拿 A 的身份撞 B 的工作区，**不抛异常**
  · `app/api/search.py`、`app/api/citations.py` 里只有 TODO 注释

跳过不是偷懒，是拒绝制造假绿色：写 `def test_auth11(): pass` 会让 pytest 变绿，
而"绿"会被当成"已覆盖"。skip 在报告里看得见，绿不会。
依赖就绪当天，`auth_stack_ready` 探针会自动放行，三条用例**不改一行代码**开始真跑。

================================================================================
数据层证到什么、证不到什么（写死在这里，否则就是拿数据层冒充权限层）
================================================================================
场景 A：受限文档没删，只是属于 B 工作区
    证到：旧代次里片段仍在、归属链完整（retired 不会把归属信息抹掉）、
          按 A 的口径命中 0 行、按 B 的口径命中 >0 行。
    证不到：接口到底判没判。这里的 SQL 是我写的，只能说明**数据有区分力**，
          即"可判权"，不是"已判权"。

场景 B：文档片段被删后又回滚到旧代次
    证到：连**不 join documents、不带 deleted_at、不带 workspace** 的裸 SQL
          也读不到 —— 数据本身不在，任何实现都读不出来。
    这是结构性安全（靠 delete_document_chunks 覆盖所有代次），
    不是纪律性安全（靠每个人记得写 WHERE deleted_at IS NULL）。

场景 B 才是 AUTH-11 里"回滚不复活"的真正证据；场景 A 是"旧代次可判权"的
数据前提。两者缺一不可，但强度完全不同，不能混着说。

================================================================================
数据来路
================================================================================
自建 workspace→kb→source→document→version→两代片段，整段未提交，跑完
rollback()，库内零残留。不复用 conftest 的 kb_b / gen_b：那套固定 UUID 是
成员四 AUTH-07/08/10 的夹具，把 gen_b 从 active 改成 retired 会让他们的断言漂移。

前置条件：`docker compose up -d`。连不上时整组 skipped，不伪装成 passed。

2026-12-01 20:20 建立骨架（0 个测试函数，故意留空）；
2026-12-02 10:20 补上数据层与 HTTP 层骨架。
"""

import asyncio
import logging
import os
import uuid
from pathlib import Path

import psycopg
import pytest
from psycopg.rows import tuple_row

from app.services.index_migration import (
    activate_generation,
    config_fingerprint,
    rollback_generation,
    start_generation,
)
from app.services.indexing import delete_document_chunks, index_version

ROOT = Path(__file__).resolve().parent.parent

CFG = {"max_chars": 400, "overlap": 50, "min_chars": 80}

# 与 tests/conftest.py 的 SECRET_MARKER 同一个词，04 报告与讲义都按它断言。
SECRET_MARKER = "B工作区保密制度正文"

SECRET_DOC = (
    "# 财务管理制度\n\n## 1. 保密要求\n\n"
    f"{SECRET_MARKER}：财务部专用制度，外部工作区不得读取。\n"
)
NORMAL_DOC = "# 印章管理办法\n\n## 1. 用印申请\n\n用印需部门负责人审批，登记后用印。\n"

# 探针用的固定 ID：来自 conftest 的 ID 表，换成别的值就探不到真实成员关系
_PROBE_USER_A = "aaaa0000-0000-4000-8000-000000000001"
_PROBE_WORKSPACE_B = "11111111-1111-4111-8111-000000000002"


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
        pytest.skip(f"数据库不可用，AUTH-11 数据层跳过：{type(exc).__name__}: {exc}")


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
            (f"t-m307-{label}-{uuid.uuid4().hex[:8]}",),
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
        cur.execute(
            "UPDATE documents SET current_version_id = %s WHERE id = %s", (ver, doc)
        )
    return doc, ver


def _set_status(conn, gen: str, status: str) -> None:
    """绕过状态机直接改状态：只为把代次摆到用例需要的起点。"""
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


def _workspace_of(conn, kb: str) -> str:
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT workspace_id::text FROM knowledge_bases WHERE id = %s", (kb,)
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


def _build_two_generations(conn, label: str):
    """造出 G1、G2 两代，都写到 ready，但**不激活**。

    返回 (ws, kb, g1, g2, doc_secret, ver_secret, doc_other, ver_other)。
    两代都写了同一批文档的片段 —— 这正是"换规则重建"之后的正常状态。
    """
    ws, kb = _new_kb(conn, label)
    doc_secret, ver_secret = _new_doc(conn, ws, kb, f"{label}-secret")
    doc_other, ver_other = _new_doc(conn, ws, kb, f"{label}-other")

    g1 = start_generation(conn, kb, config_fingerprint(CFG))
    _write_chunks(conn, g1, ver_secret, SECRET_DOC)
    _write_chunks(conn, g1, ver_other, NORMAL_DOC)
    _set_status(conn, g1, "ready")

    g2 = start_generation(conn, kb, config_fingerprint(CFG))
    _write_chunks(conn, g2, ver_secret, SECRET_DOC)
    _write_chunks(conn, g2, ver_other, NORMAL_DOC)
    _set_status(conn, g2, "ready")

    return ws, kb, g1, g2, doc_secret, ver_secret, doc_other, ver_other


def _switch_to_g2(conn, kb: str, g1: str, g2: str) -> None:
    """走正式入口完成 G1→G2：先上线 G1（指针 NULL 起步），再上线 G2。

    不用手改 status + 指针，是为了让"retired 是 activate 写出来的"这一点
    也成为被测路径的一部分 —— 否则用例证明的是我自己造的状态。
    """
    activate_generation(conn, kb, g1)
    assert _status(conn, g1) == "active"
    activate_generation(conn, kb, g2)
    assert _status(conn, g1) == "retired"


def _activated_state(conn, label: str):
    """G1 已退休、G2 正上线 —— 一次完整切换之后的状态。"""
    ws, kb, g1, g2, doc_s, ver_s, doc_o, ver_o = _build_two_generations(conn, label)
    _switch_to_g2(conn, kb, g1, g2)
    return ws, kb, g1, g2, doc_s, ver_s, doc_o, ver_o


# ---------------------------------------------------------------- 查询口径


def _compliant_hits(conn, gen: str, workspace: str) -> int:
    """「合规检索 SQL」的等价物：限定代次 + 限定工作区 + 排除已删文档。

    这是成员四该写的那条 SQL 的最小内核。用它断言"接口若这么写会得到什么"。
    """
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks c"
            "  JOIN document_versions v ON v.id = c.document_version_id"
            "  JOIN documents d ON d.id = v.document_id"
            "  JOIN knowledge_bases kb ON kb.id = d.kb_id"
            " WHERE c.generation_id = %s"
            "   AND kb.workspace_id = %s"
            "   AND d.deleted_at IS NULL",
            (gen, workspace),
        )
        return cur.fetchone()[0]


def _bare_hits(conn, gen: str, ver: str) -> int:
    """「不合规检索 SQL」：只按代次过滤，不 join documents、不带 deleted_at。

    这是最坏的实现形态。场景 B 要求它也必须读到 0 —— 那才是结构性安全。
    """
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks"
            " WHERE generation_id = %s AND document_version_id = %s",
            (gen, ver),
        )
        return cur.fetchone()[0]


def _snapshot(conn, gen: str) -> list[tuple]:
    """代次内全部片段的 (chunk_no, content, source_position)，按片号排序。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT chunk_no, content, source_position FROM indexed_chunks"
            " WHERE generation_id = %s ORDER BY chunk_no",
            (gen,),
        )
        return cur.fetchall()


# ==============================================================================
# 一、数据自检：切换之后世界是什么样子
# ==============================================================================


def test_switch_wires_two_generations(conn):
    """G1 retired、G2 active、指针指 G2，且两代都有片段。

    没有这条，"旧代次读不到"可能只是因为旧代次根本没数据 —— 后面全是空转。
    """
    _, kb, g1, g2, _, ver_s, _, _ = _activated_state(conn, "wire")

    assert _status(conn, g1) == "retired"
    assert _status(conn, g2) == "active"
    assert _pointer(conn, kb) == g2
    assert _bare_hits(conn, g1, ver_s) > 0, "G1 里必须真的有片段，否则测不到东西"
    assert _bare_hits(conn, g2, ver_s) > 0


def test_retirement_does_not_touch_chunk_rows(conn):
    """退休是纯状态变更：片段的内容与位置逐字节不变。

    若实现图省事把 retired 代次的片段清掉，回滚就再也切不回去（M3-06 的
    空代次守卫会拒绝），而"回滚"这个能力本身就没意义了。
    """
    _, kb, g1, g2, *_ = _build_two_generations(conn, "retire-pure")
    before = _snapshot(conn, g1)
    assert before, "G1 必须先有片段，否则 before/after 都是空表，比不出任何东西"

    _switch_to_g2(conn, kb, g1, g2)

    assert _snapshot(conn, g1) == before


# ==============================================================================
# 二、场景 A：受限文档没删，只是属于 B —— 旧代次里"可判权"
# ==============================================================================


def test_retired_generation_still_carries_ownership(conn):
    """retired 不会把归属信息抹掉：G1 的每一片都能沿链 join 回 B 工作区。

    这条断言的是"数据可供判权"。若退休时顺手把 kb_id / document 关联断了，
    任何实现都无法按工作区过滤 —— 那是把判权的原料先毁掉。
    """
    ws, _, g1, _, _, _, _, _ = _activated_state(conn, "own")

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks c"
            "  JOIN document_versions v ON v.id = c.document_version_id"
            "  JOIN documents d ON d.id = v.document_id"
            "  JOIN knowledge_bases kb ON kb.id = d.kb_id"
            " WHERE c.generation_id = %s",
            (g1,),
        )
        total = cur.fetchone()[0]
        cur.execute(
            "SELECT count(*) FROM indexed_chunks c"
            "  JOIN document_versions v ON v.id = c.document_version_id"
            "  JOIN documents d ON d.id = v.document_id"
            "  JOIN knowledge_bases kb ON kb.id = d.kb_id"
            " WHERE c.generation_id = %s AND kb.workspace_id <> %s",
            (g1, ws),
        )
        foreign = cur.fetchone()[0]

    assert total > 0, "G1 必须有片段，否则下面那条 0 是白给的"
    assert foreign == 0, "G1 里出现了不属于本工作区的片段 —— 归属链被退休弄断了"


def test_attacker_scope_reads_nothing_from_retired(conn):
    """用 A 工作区的口径去读 G1：0 行。

    注意措辞：这证明的是"按工作区限定就读不到"，不是"接口一定做了限定"。
    接口到底判没判，要把 HTTP 层那三条跑起来才算数。
    """
    _, _, g1, _, _, _, _, _ = _activated_state(conn, "attacker")
    ws_a, _ = _new_kb(conn, "attacker-a")  # 只借它的 workspace_id 当"A 的身份"

    assert _compliant_hits(conn, g1, ws_a) == 0


def test_owner_scope_still_reads_retired(conn):
    """反向对照：B 自己的口径能读到 >0。

    没有这条，上面那条"0 行"可能只是因为整个查询写错了（表名、join、条件），
    永远返回 0 —— 那就成了用一条坏查询证明安全。
    """
    ws_b, _, g1, _, _, _, _, _ = _activated_state(conn, "owner")

    assert _compliant_hits(conn, g1, ws_b) > 0


def test_pointer_only_query_never_reaches_retired(conn):
    """「只看当前代次」的口径天然排除 retired：按指针 join 读不到 G1。

    这条同时钉住指针纪律：切换完成后指针必须指向 G2。指针若还停在 G1
    （activate 少写一条 UPDATE），这里立刻暴露。
    """
    _, kb, g1, g2, *_ = _activated_state(conn, "pointer")

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks c"
            "  JOIN knowledge_bases kb ON kb.active_generation_id = c.generation_id"
            " WHERE kb.id = %s AND c.generation_id = %s",
            (kb, g1),
        )
        assert cur.fetchone()[0] == 0
        cur.execute(
            "SELECT count(*) FROM indexed_chunks c"
            "  JOIN knowledge_bases kb ON kb.active_generation_id = c.generation_id"
            " WHERE kb.id = %s AND c.generation_id = %s",
            (kb, g2),
        )
        assert cur.fetchone()[0] > 0, "指针指向的代次必须有片段，否则指针口径整体是空转"


# ==============================================================================
# 三、场景 B：删了片段再回滚 —— 连裸 SQL 都读不到（结构性安全）
# ==============================================================================


def test_delete_clears_secret_from_both_generations(conn):
    """2A 删除四步的第 ② 步：按文档删，覆盖所有代次。

    只删当前代次的话，回滚一次内容就全回来了 —— 那正是 AUTH-11 要防的。
    """
    _, _, g1, g2, doc_s, ver_s, _, _ = _activated_state(conn, "del")

    assert _bare_hits(conn, g1, ver_s) > 0
    assert delete_document_chunks(conn, doc_s) > 0

    assert _bare_hits(conn, g1, ver_s) == 0, "旧代次漏删 = 回滚即复活"
    assert _bare_hits(conn, g2, ver_s) == 0, "当前代次漏删 = 删了还能搜到（AUTH-10）"


def test_rollback_does_not_resurrect_deleted_secret(conn):
    """删片段 → 回滚到 G1 → 旧代次里仍是 0 行，而且最裸的查询也读不到。

    这是整个 M3-07 唯一"不依赖别人写对 SQL"的断言：
    数据不在，任何实现（包括错实现）都读不出来。
    """
    ws_b, kb, g1, _, doc_s, ver_s, _, _ = _activated_state(conn, "resurrect")
    delete_document_chunks(conn, doc_s)

    rollback_generation(conn, kb, g1)

    assert _status(conn, g1) == "active"
    assert _bare_hits(conn, g1, ver_s) == 0, "旧代次成了当前代次，已删内容也跟着回来了"
    assert _compliant_hits(conn, g1, ws_b) > 0, "别的文档必须还在，否则是整代被清空"


def test_secret_text_is_nowhere_after_delete_and_rollback(conn):
    """按正文扫描：两代里都搜不到那个标记词。

    比按 version_id 计数更狠一层 —— 就算片段被"换个版本号重新挂上来"，
    只要正文还在，这条也会红。
    """
    _, kb, g1, g2, doc_s, *_ = _activated_state(conn, "scan")
    assert _compliant_hits(conn, g1, _workspace_of(conn, kb)) > 0, (
        "删之前必须真的能搜到"
    )

    delete_document_chunks(conn, doc_s)
    rollback_generation(conn, kb, g1)

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT count(*) FROM indexed_chunks"
            " WHERE generation_id IN (%s, %s) AND content LIKE %s",
            (g1, g2, f"%{SECRET_MARKER}%"),
        )
        assert cur.fetchone()[0] == 0


def test_rollback_keeps_other_document_searchable(conn):
    """反向对照：同一 kb 里没被删的文档，回滚后照常可检索。

    防"整代被删空"造成的假安全：如果 G1 只剩 0 行，前面所有 0 都没有意义，
    而 M3-06 的空代次守卫还会因此拒绝回滚。
    """
    _, kb, g1, _, doc_s, _, _, ver_o = _activated_state(conn, "keep-other")
    delete_document_chunks(conn, doc_s)

    rollback_generation(conn, kb, g1)

    assert _bare_hits(conn, g1, ver_o) > 0
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(
            "SELECT content FROM indexed_chunks"
            " WHERE generation_id = %s AND document_version_id = %s LIMIT 1",
            (g1, ver_o),
        )
        assert "用印" in cur.fetchone()[0]


# ==============================================================================
# 四、护栏：不存在"按代次直读"的旁路入口
# ==============================================================================


def test_no_endpoint_accepts_a_generation_id():
    """除代次管理入口外，任何接口都不许接受 generation_id —— 那是绕过判权的旁路。

    代次管理三条路径（构建/激活/回滚）是契约 D1 扩展，admin-only，
    只改状态、不按代次读内容，因此放行；其余把 generation_id 当查询/读参的
    入口仍然禁止——那会绕过"检索只看当前代次"的约束。
    """
    from app.main import app

    allowed_management_paths = {
        "/workspaces/{wid}/knowledge-bases/{kid}/generations",
        "/workspaces/{wid}/knowledge-bases/{kid}/generations/{gen_id}/activate",
        "/workspaces/{wid}/knowledge-bases/{kid}/generations/rollback",
    }

    offenders = []
    for path, item in app.openapi()["paths"].items():
        if "generation" in path.lower() and path not in allowed_management_paths:
            offenders.append(path)
        for method, op in item.items():
            if method not in {"get", "post", "put", "patch", "delete"}:
                continue
            for param in op.get("parameters", []):
                name = str(param.get("name", "")).lower()
                is_management_id = (
                    path in allowed_management_paths and param.get("in") == "path"
                )
                if "generation" in name and not is_management_id:
                    offenders.append(f"{method.upper()} {path}?{param['name']}")

    assert offenders == [], f"出现了按代次直读的入口：{offenders}"


# ==============================================================================
# 五、HTTP 层：状态码 + 响应体 + 日志（依赖未就绪时 SKIPPED）
# ==============================================================================


def _require_rejects() -> tuple[bool, str]:
    """行为探针：拿 A 的身份撞 B 的工作区，require() 会不会拒绝。

    不扫源码里的 "STUB" 字样 —— 注释删了逻辑还是桩时会假阴性，
    改了实现却留着注释时会假阳性。唯一有意义的问题是"它拦不拦"。
    """
    from app.auth.identity import Principal
    from app.auth.policy import require

    async def probe():
        try:
            await require(Principal(user_id=_PROBE_USER_A), _PROBE_WORKSPACE_B, "read")
            return False, "require() 放行了：A 的身份读 B 的工作区没有被拒"
        except Exception as exc:
            code = getattr(exc, "status_code", None)
            if code in (403, 404):
                return True, ""
            return False, f"require() 抛了非鉴权异常：{type(exc).__name__}: {exc}"

    try:
        return asyncio.run(probe())
    except Exception as exc:  # 连探针都跑不起来：按未就绪处理，不误判为就绪
        return False, f"鉴权探针无法执行：{type(exc).__name__}: {exc}"


def _missing_deps() -> list[str]:
    from app.main import app

    reasons: list[str] = []
    ok, why = _require_rejects()
    if not ok:
        reasons.append(why)

    paths = app.openapi()["paths"]
    if not any(p.endswith("/search") for p in paths):
        reasons.append("POST .../search 未实现（app/api/search.py 里只有 TODO）")
    if not any(p.startswith("/citations/{") for p in paths):
        reasons.append(
            "GET /citations/{cid} 未实现（app/api/citations.py 里只有 TODO）"
        )
    return reasons


@pytest.fixture
def auth_stack_ready():
    """依赖没就绪就跳到"跳过"，不是"通过"。"""
    reasons = _missing_deps()
    if reasons:
        pytest.skip("AUTH-11 HTTP 层依赖未就绪：" + "；".join(reasons))


def test_search_in_workspace_a_returns_no_secret(client, ids, tokens, auth_stack_ready):
    """在 A 自己的知识库里搜 B 的标记词：无命中，响应体不含正文。

    这里的请求是"合规的"（A 搜 A 的库），所以不能期望 403 —— 期望的是
    检索范围被限定在 A、命中为空。若实现返回 403 也接受（同样是拒绝）。
    """
    resp = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases/{ids['kb_a']}/search",
        json={"query": SECRET_MARKER},
        headers={"Authorization": tokens["user_a"]},
    )

    assert resp.status_code in (200, 403, 404), resp.text
    if resp.status_code == 200:
        assert resp.json().get("items") == [], "A 搜到了不属于自己的工作区内容"
    assert SECRET_MARKER not in resp.text
    assert "财务管理制度" not in resp.text, "连文档名都不该出现"


def test_citation_of_b_secret_is_rejected_for_a_member(
    client, ids, tokens, auth_stack_ready
):
    """拿 B 的 cid 让 A 打开：拒绝，且不返回 content。"""
    resp = client.get(
        f"/citations/{ids['citation_b']}",
        headers={"Authorization": tokens["user_a"]},
    )

    assert resp.status_code in (403, 404), f"越权打开引用没被拒：{resp.status_code}"
    assert SECRET_MARKER not in resp.text
    is_json = resp.headers.get("content-type", "").startswith("application/json")
    body = resp.json() if is_json else {}
    assert "content" not in body, "拒绝的响应里不该带 content 字段"


def test_rejection_does_not_leak_secret_into_logs(
    client, ids, tokens, auth_stack_ready, caplog
):
    """日志里也不许出现正文 —— 拒绝时顺手把内容打进日志，等于换个地方泄露。"""
    with caplog.at_level(logging.DEBUG):
        client.get(
            f"/citations/{ids['citation_b']}",
            headers={"Authorization": tokens["user_a"]},
        )

    assert SECRET_MARKER not in caplog.text
