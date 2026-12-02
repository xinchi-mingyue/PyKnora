"""代次切换入口：建一代、切上去、切回来。

用法
    # 正式建代次：显式告诉脚本每个 version_id 用哪份正文
    python scripts/switch_generation.py --kb <uuid> --build --dry-run \
        --text <ver_id>=<path> [--text <ver_id>=<path> ...]

    # 只验证脚本本身能不能跑通：用 tests/fixtures 下三份夹具
    python scripts/switch_generation.py --kb <uuid> --build --fixtures

    python scripts/switch_generation.py --kb <uuid> --to <gen_id> --yes
    python scripts/switch_generation.py --kb <uuid> --rollback --yes

为什么文本必须显式传入，没有默认值
    document_versions 里没有正文列（契约 B4 遗留），正文只能由调用方给。
    早先这脚本默认读 tests/fixtures 下三份夹具"自动配对"——那等于让脚本替业务
    决定切哪份文件，而它挑的是测试数据。最坏的结果不是报错，是它能跑通、输出
    一排像模像样的片段数，然后被当成"重建完成"写进文档。
    所以现在：--text 与 --fixtures 都不给就直接退出；给了 --fixtures 也会打印
    [warn ] 说明这组数字只代表夹具。正式建代次一律 --text。

为什么是脚本，不是 HTTP 接口
    契约 D1 的九条路径里没有"切换代次"。擅自加一条就改了五人公共契约，别人
    的 Mock、测试、前端都要跟着动。今天的正确形态是管理员脚本 + 测试调用；
    真需要接口时走契约修订（全组同意 + 留痕），不由 2B 单方面加。

为什么 --build 停在 ready，不自动激活
    分两步才看得见中间态：建完是 ready、指针没动。这是"构建失败不影响线上"
    这句话唯一的画面级证据——不是靠回滚实现的，是靠"根本没切过"实现的。
    02 文档场景④要的正是"构建后、切换前"的这组数据。

为什么 --build 不需要 --yes，--to/--rollback 需要
    三个动作的危险程度不同：--build 只新增一代，线上读的仍是旧代次，建错了
    删掉即可；--to/--rollback 改的是 knowledge_bases.active_generation_id，
    一改就是全库检索口径变了。所以前者直接执行，后者不带 --yes 只打印预览。

为什么分三段事务，且失败时是 commit 不是 rollback
    这是本脚本最容易写错的一处。fill_generation 失败时会在函数内
    UPDATE ... status='failed' 再抛；validate_generation 失败时会 _abandon
    （清片段 + 置 failed）再抛。若脚本在 except 里统一 rollback()，这两处清理
    会被一起抹掉，代次留在 building 且带着脏片段——下次 --build 会被
    "该 kb 已有一代在 building"直接拒绝，脚本把自己锁死。
    所以：每段成功即 commit；某段失败时先尝试 commit 那一小段失败标记，
    提交不了再 rollback。整体回滚只用在"还没开始写"的阶段。

退出码
    0  操作完成
    1  参数错误 / 连不上库 / 文件缺失 / 知识库不存在
    2  业务拒绝（代次状态不对、校验不过、没有可回滚的代次）
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.services.index_migration import (  # noqa: E402
    activate_generation,
    config_fingerprint,
    fill_generation,
    rollback_generation,
    start_generation,
    validate_generation,
)
from app.services.indexing import DEFAULT_CHUNK_CFG  # noqa: E402

EXIT_OK = 0
EXIT_PARAM = 1
EXIT_FAIL = 2

# --fixtures 用的顺序。故意写死成常量而不是"扫目录"：目录里将来会加别的夹具，
# 扫目录等于让脚本的输出取决于文件夹里恰好有什么，配对就不可复现了。
# 这份常量只在 --fixtures 显式开启时生效，绝不能做默认值——见模块 docstring。
FIXTURE_ORDER = (
    ROOT / "tests/fixtures/workspace-a/travel_policy_v1.md",
    ROOT / "tests/fixtures/workspace-a/travel_policy_v2.md",
    ROOT / "tests/fixtures/workspace-b/finance_secret.md",
)


# ---------------------------------------------------------------------------
# 连接
# ---------------------------------------------------------------------------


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

        # autocommit=False：commit 由本脚本显式做，且每段只做一次。
        # 用 autocommit=True 会让"三段事务"这个设计失效，中途失败也没得回滚。
        return psycopg.connect(dsn, connect_timeout=3)
    except Exception as exc:  # noqa: BLE001 —— 连不上就是连不上，原样报
        print(f"[--] 连库失败：{type(exc).__name__}: {exc}")
        print("     先确认容器：docker compose up -d")
        return None


# ---------------------------------------------------------------------------
# 只读查询
# ---------------------------------------------------------------------------

_KB_SQL = """
SELECT kb.id::text, kb.name, kb.active_generation_id::text,
       kb.deleted_at IS NOT NULL AS soft_deleted
  FROM knowledge_bases kb
 WHERE kb.id = %s
"""

_GENS_SQL = """
SELECT id::text, generation_no, status, config_fingerprint
  FROM index_generations
 WHERE kb_id = %s
 ORDER BY generation_no
"""

# 只取"当前版本"：全库重建只重建当前有效的那一份。历史版本若也进来，
# 同一文档会有两份内容同时可检索，直接违反"改 v2 后旧版退出检索"。
_PAIR_SQL = """
SELECT d.logical_name, dv.id::text, dv.version_no
  FROM documents d
  JOIN document_versions dv ON dv.id = d.current_version_id
 WHERE d.kb_id = %s AND d.deleted_at IS NULL
 ORDER BY d.created_at, dv.version_no
"""


def _fetch_kb(conn, kb_id: str):
    with conn.cursor() as cur:
        cur.execute(_KB_SQL, (kb_id,))
        return cur.fetchone()


def _fetch_gens(conn, kb_id: str):
    with conn.cursor() as cur:
        cur.execute(_GENS_SQL, (kb_id,))
        return cur.fetchall()


def _short(uuid_text: str | None) -> str:
    return "—" if not uuid_text else uuid_text[:8] + "…"


def _gen_label(no: int, status: str) -> str:
    return f"G{no}(#{no}, {status})"


def _active_label(gens) -> str:
    for gen_id, no, status, _fp in gens:
        if status == "active":
            return _gen_label(no, status)
    return "无"


def _print_state(conn, kb_id: str, label: str) -> None:
    kb = _fetch_kb(conn, kb_id)
    gens = _fetch_gens(conn, kb_id)
    name, active_id = kb[1], kb[2]
    all_gens = " ".join(_gen_label(no, st) for _i, no, st, _f in gens) or "（无代次）"
    print(
        f"[{label:<6}] kb={name}({_short(kb_id)})  "
        f"active={_active_label(gens) if not active_id else _label_by_id(gens, active_id)}  "
        f"|  {all_gens}"
    )


def _label_by_id(gens, gen_id: str) -> str:
    for gid, no, status, _fp in gens:
        if gid == gen_id:
            return _gen_label(no, status)
    return f"<{_short(gen_id)}>"


def _chunk_counts(conn, gens) -> str:
    parts = []
    with conn.cursor() as cur:
        for gen_id, no, _status, _fp in gens:
            cur.execute(
                "SELECT count(*) FROM indexed_chunks WHERE generation_id = %s",
                (gen_id,),
            )
            parts.append(f"G{no}={cur.fetchone()[0]}")
    return "  ".join(parts) if parts else "（无）"


# ---------------------------------------------------------------------------
# 配对：文本从哪来
# ---------------------------------------------------------------------------


_ERR_BOTH_SOURCES = (
    "--text 与 --fixtures 只能二选一：--text 是按你点名的文件建，"
    "--fixtures 是用测试夹具建；混用的话，出错时没人说得清哪一行是猜的"
)
_ERR_NO_SOURCE = (
    "没有指定文本来源。库里没有正文列，脚本不替你猜该切哪份文件：\n"
    "        --text <version_id>=<path>   逐个指定（正式建代次用这个）\n"
    "        --fixtures                   用 tests/fixtures 下三份夹具（只验证脚本本身）"
)


def _text_source_error(args) -> str | None:
    """--build 的文本来源校验，返回错误文案或 None。

    为什么放在连库之前
        这是纯参数错误，不该先连库、先打印 before 状态、先算指纹，最后才告诉
        用户"你忘了 --text"。更实际的理由：连库失败时，真实原因会被这条参数
        错误挡住，排查方向就偏了。
    """
    if not args.build:
        return None
    if args.text and args.fixtures:
        return _ERR_BOTH_SOURCES
    if not args.text and not args.fixtures:
        return _ERR_NO_SOURCE
    return None


def _resolve_items(
    conn, kb_id: str, explicit: list[str] | None, use_fixtures: bool
):
    """返回 [(version_id, text)]；顺带把配对表打出来供核对。

    两个来源互斥，且必须由调用方点名：
      --text      逐个指定，脚本不猜（正式用法）
      --fixtures  用 tests/fixtures 下三份夹具（只用于验证脚本本身）

    为什么不给"你没说我就用夹具"这种兜底
        兜底最容易被当成正规用法：命令短、能跑通、输出好看，于是它就成了默认
        路径，而它切的是测试数据。缺省必须是失败，让人当场决定切哪份文件。
    """
    if explicit and use_fixtures:
        raise ValueError(_ERR_BOTH_SOURCES)
    if not explicit and not use_fixtures:
        raise ValueError(_ERR_NO_SOURCE)

    if explicit:
        items = []
        for spec in explicit:
            if "=" not in spec:
                raise ValueError(
                    f"--text 的格式是 <version_id>=<path>，收到 {spec!r}"
                )
            version_id, raw_path = spec.split("=", 1)
            path = Path(raw_path)
            if not path.is_absolute():
                path = ROOT / path
            if not path.exists():
                raise ValueError(f"文件不存在：{path}")
            text = path.read_text(encoding="utf-8")
            items.append((version_id.strip(), text))
            print(
                f"[pair ] 手工指定  ver={_short(version_id.strip())}  "
                f"← {path.name}（{len(text)} 字）"
            )
        return items

    print(
        "[warn ] --fixtures：本次用的是 tests/fixtures 下的测试夹具，"
        "片段数只代表这组输入，不是业务数据；正式建代次请改用 --text"
    )
    with conn.cursor() as cur:
        cur.execute(_PAIR_SQL, (kb_id,))
        rows = cur.fetchall()

    if not rows:
        raise ValueError(
            "这个知识库下没有「未删除且已有当前版本」的文档，没有东西可重建。"
            "先用 --text <version_id>=<path> 指定，或先把文档导进来"
        )
    if len(rows) > len(FIXTURE_ORDER):
        raise ValueError(
            f"该 kb 有 {len(rows)} 个可重建版本，但自动配对只有 "
            f"{len(FIXTURE_ORDER)} 份夹具；多出来的不猜。"
            "请改用 --text 逐个指定"
        )

    items = []
    for (doc_name, version_id, version_no), fixture in zip(rows, FIXTURE_ORDER):
        text = fixture.read_text(encoding="utf-8")
        items.append((version_id, text))
        print(
            f"[pair ] {doc_name}  ver={_short(version_id)}(#{version_no})  "
            f"← {fixture.name}（{len(text)} 字）"
        )
    return items


# ---------------------------------------------------------------------------
# 三个动作
# ---------------------------------------------------------------------------


def _chunk_cfg(args) -> dict[str, int]:
    """默认值 + 命令行覆盖。

    改这三个数就是改"当前这套规则"，指纹会跟着变——这正是建新代次的触发条件。
    若三个都没给，指纹与 G1 相同，脚本会在输出里提示"这是重建不是换规则"。
    """
    cfg = dict(DEFAULT_CHUNK_CFG)
    for key, value in (
        ("max_chars", args.max_chars),
        ("overlap", args.overlap),
        ("min_chars", args.min_chars),
    ):
        if value is not None:
            cfg[key] = value
    return cfg


def _cfg_text(cfg: dict[str, int]) -> str:
    return ", ".join(f"{k}={v}" for k, v in sorted(cfg.items()))


def _fail(prefix: str, exc: Exception) -> int:
    print(f"[fail ] {prefix}：{type(exc).__name__}: {exc}")
    return EXIT_FAIL


def _commit_failure_mark(conn) -> None:
    """把"这一代失败了"这件事落库，而不是随回滚一起消失。

    fill/validate 在抛之前已经写好 failed（validate 还清了片段），但它们都在
    尚未提交的事务里。这里 commit 一次，是为了让 next 次 --build 不被自己的
    历史 building 挡住；commit 失败（事务已 aborted）才退回 rollback。
    """
    try:
        conn.commit()
    except Exception:  # noqa: BLE001 —— 事务已坏，只能放弃这一小段
        conn.rollback()


def run_build(conn, kb_id: str, args) -> int:
    kb = _fetch_kb(conn, kb_id)
    if kb is None:
        print(f"[--] 知识库不存在：{kb_id}")
        return EXIT_PARAM
    if kb[3]:
        print(f"[--] 知识库已逻辑删除，不再建代次：{kb[1]}")
        return EXIT_FAIL

    print("=" * 72)
    _print_state(conn, kb_id, "before")

    cfg = _chunk_cfg(args)
    fp = config_fingerprint(cfg)
    print(f"[cfg  ] fingerprint={fp}  ({_cfg_text(cfg)})")

    try:
        items = _resolve_items(conn, kb_id, args.text, args.fixtures)
    except ValueError as exc:
        print(f"[--] {exc}")
        return EXIT_PARAM

    gens = _fetch_gens(conn, kb_id)
    next_no = max((no for _i, no, _s, _f in gens), default=0) + 1
    active_fp = next((f for _i, _n, s, f in gens if s == "active"), None)
    if active_fp == fp:
        print(
            "[note ] 指纹与当前 active 代次相同：这是「重建同一套规则」，"
            "不是「换规则」。两代内容应当完全一致，可用于验证重建的确定性。"
        )

    if args.dry_run:
        print(
            f"[plan ] 将新建 G{next_no}（building）→ 填充 {len(items)} 个版本 → "
            f"校验 → ready；active 不变"
        )
        print("[done ] dry-run：未写库。去掉 --dry-run 才真正执行")
        return EXIT_OK

    try:
        gen_id = start_generation(conn, kb_id, fp)
        conn.commit()
        print(f"[build] G{next_no}({_short(gen_id)}) building")
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return _fail("新建代次失败", exc)

    try:
        written = fill_generation(conn, gen_id, items, cfg=cfg)
        conn.commit()
        print(f"[build] 填充完成：{written} 片")
    except Exception as exc:  # noqa: BLE001
        _commit_failure_mark(conn)
        return _fail("填充失败（代次已置 failed，线上仍是旧代次）", exc)

    try:
        validate_generation(conn, gen_id)
        conn.commit()
        print("[build] 校验通过：ready")
    except Exception as exc:  # noqa: BLE001
        _commit_failure_mark(conn)
        return _fail("校验不过（该代次已废、片段已清，线上仍是旧代次）", exc)

    gens = _fetch_gens(conn, kb_id)
    print("[after] active 未变（构建不影响线上）")
    _print_state(conn, kb_id, "after")
    print("[chunks] " + _chunk_counts(conn, gens))
    print(f"[next ] 确认无误后执行：--kb {kb_id} --to {gen_id} --yes")
    return EXIT_OK


def run_to(conn, kb_id: str, gen_id: str, args) -> int:
    kb = _fetch_kb(conn, kb_id)
    if kb is None:
        print(f"[--] 知识库不存在：{kb_id}")
        return EXIT_PARAM

    print("=" * 72)
    _print_state(conn, kb_id, "before")

    target = next((g for g in _fetch_gens(conn, kb_id) if g[0] == gen_id), None)
    if target is None:
        print(f"[--] 代次 {gen_id} 不属于知识库 {kb_id}")
        return EXIT_FAIL
    if target[2] != "ready":
        print(
            f"[--] 目标代次状态是 {target[2]!r}，只有 ready 才能激活。"
            "building 请先等校验完成；retired 请用 --rollback"
        )
        return EXIT_FAIL

    if args.dry_run:
        print(f"[plan ] 将激活 G{target[1]}，旧 active 退休、指针改向它")
        print("[done ] dry-run：未写库。加 --yes 才真正切换")
        return EXIT_OK

    try:
        activate_generation(conn, kb_id, gen_id)
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return _fail("激活失败", exc)

    gens = _fetch_gens(conn, kb_id)
    print("[action] activate " + _gen_label(target[1], "active"))
    _print_state(conn, kb_id, "after")
    print("[chunks] " + _chunk_counts(conn, gens))
    return EXIT_OK


def run_rollback(conn, kb_id: str, explicit_to: str | None, args) -> int:
    kb = _fetch_kb(conn, kb_id)
    if kb is None:
        print(f"[--] 知识库不存在：{kb_id}")
        return EXIT_PARAM

    print("=" * 72)
    _print_state(conn, kb_id, "before")

    gens = _fetch_gens(conn, kb_id)
    if explicit_to:
        target = next((g for g in gens if g[0] == explicit_to), None)
    else:
        # 默认取最近一次被换下来的那一代。generation_no 最大 = 最近构建的，
        # 也就是最可能"刚被换下、想切回去"的那个。
        retired = [g for g in gens if g[2] == "retired"]
        target = max(retired, key=lambda g: g[1]) if retired else None

    if target is None:
        print(
            "[--] 这个知识库没有可回滚的代次"
            "（需要一代曾经上线、后来被换下来，即 status='retired'）"
        )
        return EXIT_FAIL
    if target[2] != "retired":
        print(
            f"[--] 目标代次状态是 {target[2]!r}，只有 retired 才能回滚。"
            "ready 请用 --to；active 已经是它了"
        )
        return EXIT_FAIL

    print(f"[plan ] 目标：G{target[1]}({_short(target[0])})")
    if args.dry_run:
        print("[done ] dry-run：未写库。加 --yes 才真正回滚")
        return EXIT_OK

    try:
        rollback_generation(conn, kb_id, target[0])
        conn.commit()
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        return _fail("回滚失败", exc)

    gens = _fetch_gens(conn, kb_id)
    print("[action] rollback → " + _gen_label(target[1], "active"))
    _print_state(conn, kb_id, "after")
    print("[chunks] " + _chunk_counts(conn, gens))
    print(
        "[note ] 回滚只改指针，不恢复内容、不解除删除与撤权："
        "旧代次里的片段仍需过权限判定"
    )
    return EXIT_OK


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="索引代次切换：建一代、切上去、切回来（不新增 HTTP 接口）",
    )
    parser.add_argument("--kb", required=True, help="知识库 UUID")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--build", action="store_true", help="新建一代并校验到 ready（不激活）")
    action.add_argument("--to", metavar="GEN_ID", help="把指定代次切上线（只认 ready）")
    action.add_argument("--rollback", action="store_true", help="切回最近一个 retired 代次")

    parser.add_argument(
        "--text",
        action="append",
        metavar="VER_ID=PATH",
        help="显式指定版本与正文文件，可重复；与 --fixtures 互斥、必填其一",
    )
    parser.add_argument(
        "--fixtures",
        action="store_true",
        help="用 tests/fixtures 下三份夹具自动配对（只验证脚本本身，会打印警告）",
    )
    parser.add_argument("--max-chars", type=int, help="覆盖切分长度（默认取 DEFAULT_CHUNK_CFG）")
    parser.add_argument("--overlap", type=int, help="覆盖片段重叠字数")
    parser.add_argument("--min-chars", type=int, help="覆盖尾片合并阈值")
    parser.add_argument("--dry-run", action="store_true", help="只打印将做什么，不改库")
    parser.add_argument(
        "--yes",
        action="store_true",
        help="确认执行 --to / --rollback（不带则自动 dry-run）。--build 不需要",
    )
    args = parser.parse_args(argv)

    # --build 只新增一代、不动指针，允许直接执行；--to/--rollback 改线上口径，
    # 不带 --yes 一律降级成预览。
    if (args.to or args.rollback) and not args.yes:
        args.dry_run = True

    err = _text_source_error(args)
    if err:
        print(f"[--] {err}")
        return EXIT_PARAM

    conn = _connect()
    if conn is None:
        return EXIT_PARAM

    try:
        if args.build:
            return run_build(conn, args.kb, args)
        if args.to:
            return run_to(conn, args.kb, args.to, args)
        return run_rollback(conn, args.kb, None, args)
    except KeyboardInterrupt:
        print("\n[--] 已中断")
        return EXIT_PARAM
    finally:
        conn.rollback()
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
