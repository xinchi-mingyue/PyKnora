"""M3-11 删除清理验收：删前删后片段数，按代次 × 版本摊开。

用法
    python scripts/check_delete_cleanup.py --document-id <uuid>            # 只看，不删
    python scripts/check_delete_cleanup.py --document-id <uuid> --apply    # 真删，提交
    python scripts/check_delete_cleanup.py --orphans                       # 全库扫残留

为什么要有这个脚本，而不是只给 2A 那段 SQL
    那段 SQL 只能证明"语句写得对"。联调要证明的是另一件事：**2A 在他自己的
    删除路径里真的调了、而且删干净了**。两件事之间隔着一次调用。
    脚本把"删前多少片、删后多少片"摊成一张表，双方看同一份输出，不用口头对数字。

为什么默认只读、--apply 要显式加
    删除不可逆。先让 2A 用只读模式看一眼：这个 document_id 底下到底有没有片段、
    分布在几代几次。id 传错时这一段会是 0 行 —— 那一秒就能发现，而不是等
    删完之后怀疑"怎么什么都没发生"。

为什么 --orphans 单独一个开关
    "覆盖所有代次"最硬的证据不是单个 id 归零，而是全库没有"文档已软删、片段
    还留着"的残留。但这条会照出历史脏数据（别人的测试残留、手工造的数据），
    默认跑会让输出很吵，所以做成显式开关。

退出码
    0  检查通过
    1  参数错误 / 连不上库 / 文档不存在
    2  验收不成立（删前就是 0、删后不为 0、或 --orphans 扫出残留）

不写文件；只在带 --apply 时改动 indexed_chunks，且**只删片段**
（documents / document_versions / sources 一行不动，那是 2A 的表）。
"""

from __future__ import annotations

import argparse
import os
import sys
import unicodedata
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

EXIT_OK = 0
EXIT_PARAM = 1
EXIT_FAIL = 2


def _dsn() -> str | None:
    dsn = os.environ.get("DATABASE_URL")
    if dsn:
        return dsn
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip()
    return None


def _connect():
    dsn = _dsn()
    if not dsn:
        print("[--] 读不到 DATABASE_URL（.env 缺失或没设环境变量）")
        return None
    try:
        import psycopg

        return psycopg.connect(dsn, connect_timeout=3)
    except Exception as exc:  # noqa: BLE001 —— 连不上就是连不上，原样报
        print(f"[--] 连库失败：{type(exc).__name__}: {exc}")
        print("     先确认容器：docker compose up -d")
        return None


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

_DOC_SQL = """
SELECT d.id::text,
       d.logical_name,
       kb.id::text,
       kb.name,
       d.deleted_at IS NOT NULL AS soft_deleted,
       kb.active_generation_id::text
  FROM documents d
  JOIN knowledge_bases kb ON kb.id = d.kb_id
 WHERE d.id = %s
"""

# 只列"有片段"的组合。某版本在某代次没有片段，本来就不该出现在表里 ——
# 这张表要回答的是"还剩下什么"，不是"理论上应该有什么"。
_BREAKDOWN_SQL = """
SELECT g.generation_no,
       g.status,
       v.version_no,
       v.parse_status,
       count(*) AS chunk_count
  FROM indexed_chunks c
  JOIN index_generations  g ON g.id = c.generation_id
  JOIN document_versions  v ON v.id = c.document_version_id
 WHERE v.document_id = %s
 GROUP BY g.generation_no, g.status, v.version_no, v.parse_status
 ORDER BY g.generation_no, v.version_no
"""

_ORPHAN_SQL = """
SELECT d.id::text,
       d.logical_name,
       kb.name,
       d.deleted_at,
       count(*) AS chunk_count,
       count(DISTINCT c.generation_id) AS generation_count
  FROM indexed_chunks c
  JOIN document_versions v ON v.id = c.document_version_id
  JOIN documents        d ON d.id = v.document_id
  JOIN knowledge_bases kb ON kb.id = d.kb_id
 WHERE d.deleted_at IS NOT NULL
 GROUP BY d.id, d.logical_name, kb.name, d.deleted_at
 ORDER BY chunk_count DESC
"""


def _doc_info(conn, document_id: str) -> tuple | None:
    with conn.cursor() as cur:
        cur.execute(_DOC_SQL, (document_id,))
        return cur.fetchone()


def _breakdown(conn, document_id: str) -> list[tuple]:
    with conn.cursor() as cur:
        cur.execute(_BREAKDOWN_SQL, (document_id,))
        return cur.fetchall()


def _w(text: str) -> int:
    """显示宽度：中文/全角算 2，其余算 1。

    str.format 的 `<8` 按**字符数**补空格，中文占两个终端格，直接用会错位。
    """
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


def _pad(text: str, width: int, *, right: bool = False) -> str:
    gap = " " * max(width - _w(text), 0)
    return gap + text if right else text + gap


def _print_breakdown(rows: list[tuple]) -> int:
    if not rows:
        print("     （无片段）")
        return 0
    print(
        f"     {_pad('代次', 8)}{_pad('状态', 10)}{_pad('版本', 8)}"
        f"{_pad('解析状态', 12)}{_pad('片段数', 8, right=True)}"
    )
    print(f"     {'-' * 44}")
    total = 0
    for gen_no, gen_status, ver_no, parse_status, n in rows:
        print(
            f"     {_pad(f'G{gen_no}', 8)}{_pad(gen_status, 10)}"
            f"{_pad(f'v{ver_no}', 8)}{_pad(parse_status, 12)}"
            f"{_pad(str(n), 8, right=True)}"
        )
        total += n
    print(f"     {_pad('合计', 38)}{_pad(str(total), 8, right=True)}")
    return total


def run_document(conn, document_id: str, *, apply: bool) -> int:
    try:
        uuid.UUID(document_id)
    except (ValueError, AttributeError, TypeError):
        # 手抄 id 少一位很常见。不先拦的话，PostgreSQL 只会回一句
        # invalid input syntax for type uuid —— 不告诉你是哪个参数、也不告诉你怎么改。
        print(f"[--] 不是合法 UUID：{document_id!r}")
        print(
            "     document_id 是 documents.id，36 位带连字符。别拿 logical_name 当 id。"
        )
        return EXIT_PARAM

    info = _doc_info(conn, document_id)
    if info is None:
        print(f"[--] documents 里没有 {document_id}")
        print("     这个 id 是错的。我的删除函数对不存在的 id 会静默返回 0，")
        print('     所以这里必须先拦住 —— 否则"删了 0 行"会被误读成"删干净了"。')
        return EXIT_PARAM

    doc_id, name, kb_id, kb_name, soft_deleted, active_gen = info
    print(f"文档：{name}")
    print(f"  id       {doc_id}")
    print(f"  知识库   {kb_name}（{kb_id}）")
    print(f"  软删     {'是' if soft_deleted else '否'}")
    print(f"  当前代次 {active_gen or '（指针为空）'}")
    if soft_deleted:
        print()
        print("  注意：这份文档已经软删。窗口正是「删了但片段还在」。")
        print("        如果它是 tests/conftest.py 里 doc_deleted 那套夹具，")
        print("        删掉片段会让 AUTH-10 没有对象可测 —— 确认不是夹具再加 --apply。")
    print()

    print("删前：按代次 × 版本")
    before_rows = _breakdown(conn, document_id)
    before = _print_breakdown(before_rows)
    print()

    if before == 0:
        print("[--] 删前就是 0 片 —— 这次删除证明不了任何事")
        print("     要么文档从没被索引过，要么已经被清过一次。")
        print('     换一份"索引里有片段"的文档再跑，否则 04 报告里不能填这条。')
        return EXIT_FAIL

    if not apply:
        print("[OK] 只读模式：以上是删前状态，什么都没改。")
        print(f"     确认无误后加 --apply 执行删除（将删除 {before} 行片段）。")
        return EXIT_OK

    # 真删：不提交，先在同一事务里复查，再决定提不提交。
    from app.services.indexing import delete_document_chunks

    deleted = delete_document_chunks(conn, document_id)
    after_rows = _breakdown(conn, document_id)
    after = sum(r[4] for r in after_rows)

    if after != 0:
        conn.rollback()
        print(f"删后仍有 {after} 片残留（已回滚，库里没变）")
        _print_breakdown(after_rows)
        print("[!!] 验收不成立：删除没有覆盖到全部代次/版本。")
        return EXIT_FAIL

    if deleted != before:
        conn.rollback()
        print(
            f"[!!] 函数返回 {deleted}，删前实际是 {before} 片 —— 差 {before - deleted} 行。"
        )
        print("     差值不为 0 说明中间有人并发动过数据，或统计口径不一致。已回滚。")
        return EXIT_FAIL

    conn.commit()
    print(f"已删除 {deleted} 行片段，已提交。")
    print("删后：按代次 × 版本")
    _print_breakdown(after_rows)
    print()
    print(f"[OK] {before} → 0，覆盖全部代次与版本。")
    print('     这行数字可以填进 04 报告 AUTH-10 的"数据层"列。')
    return EXIT_OK


def run_orphans(conn) -> int:
    with conn.cursor() as cur:
        cur.execute(_ORPHAN_SQL)
        rows = cur.fetchall()

    print("全库孤儿片段：文档已软删、片段还在")
    print()
    if not rows:
        print("[OK] 0 份。软删文档的片段全部清干净了。")
        return EXIT_OK

    total_chunks = sum(r[4] for r in rows)
    print(f"[!!] {len(rows)} 份文档仍有片段，共 {total_chunks} 行：")
    print()
    print(
        f"     {_pad('文档', 26)}{_pad('知识库', 18)}"
        f"{_pad('代次数', 8, right=True)}{_pad('片段数', 8, right=True)}  软删时间"
    )
    print(f"     {'-' * 26}{'-' * 18}{'-' * 8}{'-' * 8}  {'-' * 16}")
    for doc_id, name, kb_name, deleted_at, chunks, gens in rows[:20]:
        shown = name if _w(name) <= 24 else name[:11] + "…"
        print(
            f"     {_pad(shown, 26)}{_pad(kb_name, 18)}"
            f"{_pad(str(gens), 8, right=True)}{_pad(str(chunks), 8, right=True)}"
            f"  {deleted_at:%Y-%m-%d %H:%M}"
        )
    if len(rows) > 20:
        print(f"     …… 另有 {len(rows) - 20} 份未列出")
    print()
    print("     先别急着删。这份清单里有两类，长得一样但处置相反：")
    print()
    print("     ① 真的漏了：删除路径没走第 ② 步，片段留在库里。")
    print("        修法：delete_document_chunks(conn, document_id)，或本脚本 --apply。")
    print("     ② 刻意留的夹具：conftest 里 doc_deleted → chunk_deleted 这一对，")
    print("        故意软删了文档但不删片段，用来测「即使片段还在，检索/引用也必须")
    print("        靠 deleted_at 挡住」（AUTH-10 的防线二）。删掉它，AUTH-10 就没有")
    print("        对象可测了。")
    print()
    print("     怎么分辨：去 tests/conftest.py 搜这个名字。搜得到就是 ②，别动。")
    print("     退出码 2 的意思是「有需要人判断的残留」，不是「全是缺陷」。")
    return EXIT_FAIL


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="M3-11 删除清理验收：删前删后片段数（按代次 × 版本）",
    )
    parser.add_argument("--document-id", help="要检查的文档 UUID")
    parser.add_argument(
        "--apply", action="store_true", help="真的执行删除并提交（默认只读）"
    )
    parser.add_argument(
        "--orphans", action="store_true", help="全库扫描：软删文档是否还有片段"
    )
    args = parser.parse_args(argv)

    if not args.document_id and not args.orphans:
        parser.print_help()
        print()
        print("[--] 至少给一个：--document-id <uuid> 或 --orphans")
        return EXIT_PARAM

    conn = _connect()
    if conn is None:
        return EXIT_PARAM

    try:
        code = EXIT_OK
        if args.orphans:
            code = max(code, run_orphans(conn))
            if args.document_id:
                print()
                print("=" * 64)
                print()
        if args.document_id:
            code = max(code, run_document(conn, args.document_id, apply=args.apply))
        return code
    finally:
        conn.rollback()
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
