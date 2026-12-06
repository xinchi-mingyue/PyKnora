"""把 baseline_config.yaml 从「人工快照」变成「机械可校验的契约」。

背景（这是本模块存在的唯一理由）
    v1.2 的文件头自己写着：「本文件目前**不被任何程序读取**——run_eval.py 只吃
    命令行参数，仓库也没装 pyyaml。它是人工核对用的快照。」于是 §checks 那五条
    命令只能手工敲，第 3 条还要人眼比对三份 JSON 的 meta。基线一旦不能机械复核，
    「基线与候选可复现」就只是写在文档里的愿望——谁改了数据集，历史结果照样能
    拿来对比，只是比的已经不是同一套题。

为什么不用 pyyaml
    加依赖要改 pyproject.toml 与 uv.lock，而 uv.lock 会被本机镜像源改写
    （`--frozen` 就是为了防这个）。为读一个 250 行的自有文件引入外部解析器，
    代价大于收益。所以本模块**不实现通用 YAML 解析**，只做两件事：

        1. 按行首的顶级键（`dataset:` / `corpus:` / `day04:` …）把文件切块；
        2. 在块内用正则抽白名单里的少数值（sha256 / uuid / 整数 / 短标识）。

    超出这个子集就抽不到值，抛 BaselineError 并指出缺哪个键——**绝不返回
    None 让下游静默通过**。键名一旦改名，这里立刻炸，这正是想要的：配置与
    读取器脱钩时必须有人知道，而不是悄悄退回「没人校验」的旧状态。

六条检查（§checks 的超集）
    1 config   配置内部交叉一致：day04 段重复记录的三处必须与顶层相同
    2 dataset  数据集字节未变；题数与 breakdown 对得上
    3 corpus   三份语料字节未变；目录里未登记的 .md 只提示，不判失败
    4 results  三份基准结果与配置同源（commit 前缀 + dataset sha）
    5 db       两个 active 代次存在，片段数 137 + 88 = 225
    6 ext      pg_trgm 版本匹配

    第 1 条是 v1.2 注释里反复强调「改一处必须改两处」的地方，以前靠人盯，
    现在靠代码；第 5、6 条原先硬编码 `-d pyknora`（共享库），现在跟随
    `DATABASE_URL`——否则评测跑在隔离库、校验查共享库，两个结论会打架。

用法
    python -m eval.baseline              # 逐条打表，有 FAIL 则退出码 1
    python -m eval.baseline --json       # 机器可读，供 CI 消费
    python -m eval.baseline --skip-db    # 不连库，只校验静态部分
    python -m eval.baseline --strict     # SKIP 也算不通过（CI 用这个）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

CONFIG = ROOT / "eval" / "baseline_config.yaml"

_SHA256 = re.compile(r"[0-9a-f]{64}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_TOP_KEY = re.compile(r"^([a-z][a-z0-9_]*):")
# 语料清单的写法固定为 `- name: X` 换行 `sha256: Y`，中间没有别的内容。
_CORPUS_ITEM = re.compile(r"-\s*name:\s*(\S+)\s*\n\s*sha256:\s*([0-9a-f]{64})")


class BaselineError(RuntimeError):
    """配置里某个必须存在的键缺失，或格式与读取器的假设不符。"""


# ---------------------------------------------------------------------------
# 配置读取
# ---------------------------------------------------------------------------


def _blocks(text: str) -> dict[str, str]:
    """按行首顶级键切块。

    只看行首无缩进的 `key:`。这不是 YAML 解析：不处理锚点、多行折叠标量、
    流式映射。本文件用到的语法定量可控，超出子集会由 _need 报错兜住。
    """
    blocks: dict[str, list[str]] = {}
    current: str | None = None
    for line in text.splitlines():
        match = _TOP_KEY.match(line)
        if match:
            current = match.group(1)
            blocks[current] = [line]
        elif current is not None:
            blocks[current].append(line)
    return {key: "\n".join(lines) for key, lines in blocks.items()}


def _need(pattern: str, text: str, what: str) -> str:
    """取第一个捕获组；取不到就说清缺哪个键，而不是返回空串。"""
    match = re.search(pattern, text, re.MULTILINE)
    if not match:
        raise BaselineError(
            f"配置里找不到 {what}。baseline_config.yaml 的结构可能已变，"
            f"请同步修改 eval/baseline.py 的抽取规则。"
        )
    return match.group(1)


def _corpus_items(block: str) -> tuple[tuple[str, str], ...]:
    items = _CORPUS_ITEM.findall(block)
    if not items:
        raise BaselineError("配置里找不到语料清单（`- name:` 紧跟 `sha256:` 的结构）")
    return tuple(items)


@dataclass(frozen=True)
class Baseline:
    """配置里机器需要的那几个值。字段名与 yaml 路径对应，便于对照。"""

    version: str
    dataset_path: str
    dataset_sha256: str
    dataset_total: int
    breakdown: dict[str, int]
    corpus: tuple[tuple[str, str], ...]
    commit_full: str
    commit_short: str
    modes: tuple[str, ...]
    top_k: int
    result_files: tuple[str, ...]
    generation_model: str
    pg_trgm_version: str
    generation_ids: dict[str, str]
    day04_sha256: str
    day04_corpus: tuple[tuple[str, str], ...]
    day04_top_k: int
    day04_mode: str
    day04_model: str
    day04_chunks: int


def load(path: Path = CONFIG) -> Baseline:
    text = path.read_text(encoding="utf-8")
    blocks = _blocks(text)

    required = {"meta", "code", "dataset", "corpus", "retrieval", "day04"}
    missing = required - blocks.keys()
    if missing:
        raise BaselineError(f"配置缺少顶级段：{sorted(missing)}")

    meta, code = blocks["meta"], blocks["code"]
    dataset, corpus = blocks["dataset"], blocks["corpus"]
    retrieval, day04 = blocks["retrieval"], blocks["day04"]
    environment = blocks.get("environment", "")
    results = blocks.get("results", "")

    breakdown = {
        key: int(_need(rf"^\s+{key}:\s*(\d+)", dataset, f"dataset.breakdown.{key}"))
        for key in ("answer", "deny", "abstain")
    }

    modes_raw = _need(r"^\s+modes:\s*\[([^\]]+)\]", retrieval, "retrieval.modes")
    modes = tuple(part.strip() for part in modes_raw.split(",") if part.strip())

    day04_corpus = _corpus_items(day04)
    # day04 段里有两个 sha256 来源：dataset 一处、corpus 三条。排除掉 corpus 的，
    # 剩下那个就是 day04.dataset.sha256。
    corpus_shas = {sha for _, sha in day04_corpus}
    day04_sha256 = next(
        (sha for sha in _SHA256.findall(day04) if sha not in corpus_shas), None
    )
    if day04_sha256 is None:
        raise BaselineError("day04.dataset.sha256 缺失")

    # results 段的 `    file:` 只有四处缩进四个空格的三项命中；
    # must_not_cite 写的是 `    - file:`，前面带列表符号，不会误入。
    result_files = tuple(re.findall(r"^\s{4}file:\s*(\S+)\s*$", results, re.MULTILINE))

    generation_ids = dict(
        re.findall(rf"^\s{{4}}(kb_[ab]):\s*({_UUID.pattern})", day04, re.MULTILINE)
    )

    return Baseline(
        version=_need(r"^\s+version:\s*(\S+)", meta, "meta.version"),
        dataset_path=_need(r"^\s+path:\s*(\S+)", dataset, "dataset.path"),
        dataset_sha256=_need(
            r"^\s+sha256:\s*([0-9a-f]{64})", dataset, "dataset.sha256"
        ),
        dataset_total=int(_need(r"^\s+total:\s*(\d+)", dataset, "dataset.total")),
        breakdown=breakdown,
        corpus=_corpus_items(corpus),
        commit_full=_need(r"^\s+commit:\s*([0-9a-f]{7,40})\s*$", code, "code.commit"),
        commit_short=_need(
            r"^\s+commit_short:\s*([0-9a-f]{7,40})\s*$", code, "code.commit_short"
        ),
        modes=modes,
        top_k=int(_need(r"^\s+top_k:\s*(\d+)", retrieval, "retrieval.top_k")),
        result_files=result_files,
        generation_model=_need(
            r"^\s+generation_model:\s*(\S+)",
            environment,
            "environment.generation_model",
        ),
        pg_trgm_version=_need(
            r"^\s+extension_pg_trgm:\s*\"?([\d.]+)\"?",
            environment,
            "environment.extension_pg_trgm",
        ),
        generation_ids=generation_ids,
        day04_sha256=day04_sha256,
        day04_corpus=day04_corpus,
        day04_top_k=int(_need(r"^\s+top_k:\s*(\d+)", day04, "day04.top_k")),
        day04_mode=_need(r"^\s+retrieval_mode:\s*(\S+)", day04, "day04.retrieval_mode"),
        day04_model=_need(r"^\s+model:\s*(\S+)", day04, "day04.model"),
        day04_chunks=int(
            _need(r"^\s+chunks:\s*(\d+)", day04, "day04.index_generations.chunks")
        ),
    )


# ---------------------------------------------------------------------------
# 检查
# ---------------------------------------------------------------------------


@dataclass
class Check:
    key: str
    title: str
    ok: bool = True
    skipped: bool = False
    details: list[str] = field(default_factory=list)

    @property
    def status(self) -> str:
        if self.skipped:
            return "SKIP"
        return "PASS" if self.ok else "FAIL"

    def fail(self, message: str) -> None:
        self.ok = False
        self.details.append(message)

    def note(self, message: str) -> None:
        self.details.append(message)


def _sha256_of(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_config(cfg: Baseline) -> Check:
    """配置内部交叉一致——v1.2 注释里靠人眼盯的三处「必须一致」。"""
    check = Check("config", "配置内部交叉一致")

    if cfg.day04_sha256 != cfg.dataset_sha256:
        check.fail(
            f"day04.dataset.sha256={cfg.day04_sha256[:12]} 与顶层 "
            f"dataset.sha256={cfg.dataset_sha256[:12]} 不符"
        )
    if cfg.day04_corpus != cfg.corpus:
        check.fail("day04.corpus 与顶层 corpus.files 的条目不一致")
    if cfg.day04_top_k != cfg.top_k:
        check.fail(f"day04.top_k={cfg.day04_top_k} 与 retrieval.top_k={cfg.top_k} 不符")
    if cfg.day04_mode not in cfg.modes:
        check.fail(f"day04.retrieval_mode={cfg.day04_mode} 不在 retrieval.modes 里")
    if cfg.day04_model != cfg.generation_model:
        check.fail(
            f"day04.model={cfg.day04_model} 与 "
            f"environment.generation_model={cfg.generation_model} 不符"
        )
    total_by_behavior = sum(cfg.breakdown.values())
    if total_by_behavior != cfg.dataset_total:
        check.fail(
            f"breakdown 之和 {total_by_behavior} 与 dataset.total "
            f"{cfg.dataset_total} 不符"
        )
    if not check.ok:
        return check
    check.note(
        f"day04 与顶层 3 处重复记录一致；breakdown "
        f"{cfg.breakdown['answer']}/{cfg.breakdown['deny']}/"
        f"{cfg.breakdown['abstain']} = {total_by_behavior} 题"
    )
    return check


def check_dataset(cfg: Baseline) -> Check:
    check = Check("dataset", "数据集字节未变")
    path = ROOT / cfg.dataset_path
    if not path.exists():
        check.fail(f"{cfg.dataset_path} 不存在")
        return check

    actual = _sha256_of(path)
    if actual != cfg.dataset_sha256:
        check.fail(
            f"sha256 不符：磁盘 {actual[:16]}… / 配置 {cfg.dataset_sha256[:16]}…"
        )
        return check

    data = json.loads(path.read_text(encoding="utf-8"))
    if len(data) != cfg.dataset_total:
        check.fail(f"题数 {len(data)} 与配置 dataset.total {cfg.dataset_total} 不符")
        return check

    counts = Counter(item.get("expected_behavior") for item in data)
    for key, expected in cfg.breakdown.items():
        if counts.get(key, 0) != expected:
            check.fail(f"{key} 题 {counts.get(key, 0)} 道，配置写 {expected} 道")
    if not check.ok:
        return check
    check.note(
        f"{len(data)} 题（answer {counts['answer']} / deny {counts['deny']} / "
        f"abstain {counts['abstain']}），sha256 {cfg.dataset_sha256[:12]}"
    )
    return check


def check_corpus(cfg: Baseline) -> Check:
    check = Check("corpus", "语料字节未变")
    corpus_dir = ROOT / "eval" / "corpus"
    for name, expected in cfg.corpus:
        path = corpus_dir / name
        if not path.exists():
            check.fail(f"缺文件 {name}")
            continue
        actual = _sha256_of(path)
        if actual != expected:
            check.fail(f"{name} sha256 不符（配置 {expected[:12]}…）")

    registered = {name for name, _ in cfg.corpus}
    extras = sorted(p.name for p in corpus_dir.glob("*.md") if p.name not in registered)
    if not check.ok:
        return check
    check.note(f"{len(cfg.corpus)} 份语料与配置逐条一致")
    if extras:
        check.note(f"目录另有未登记文件（不计入语料）：{', '.join(extras)}")
    return check


def check_results(cfg: Baseline) -> Check:
    check = Check("results", "三份基准结果与配置同源")
    if not cfg.result_files:
        check.fail("配置里没解析到任何结果文件（results 段的 `    file:`）")
        return check

    for rel in cfg.result_files:
        path = ROOT / rel
        if not path.exists():
            check.fail(f"缺结果文件 {rel}")
            continue
        payload = json.loads(path.read_text(encoding="utf-8"))
        meta = payload.get("meta") or {}
        commit = str(meta.get("commit", ""))
        if not commit.startswith(cfg.commit_short):
            check.fail(
                f"{Path(rel).name} 的 commit={commit or '缺失'}，非 {cfg.commit_short}"
            )
        dataset_sha = str(meta.get("dataset_sha256", ""))
        if dataset_sha != cfg.dataset_sha256:
            check.fail(
                f"{Path(rel).name} 的 dataset_sha256={dataset_sha[:12] or '缺失'}，"
                f"非 {cfg.dataset_sha256[:12]}"
            )
    if not check.ok:
        return check
    check.note(
        f"{len(cfg.result_files)} 份结果的 meta 均为 commit {cfg.commit_short} + "
        f"dataset {cfg.dataset_sha256[:12]}"
    )
    return check


def check_db(cfg: Baseline) -> Check:
    check = Check("db", "两个 active 代次与片段数")
    try:
        import psycopg

        import app.config  # noqa: F401  # 导入即把 .env 补进 os.environ
    except Exception as exc:  # noqa: BLE001  # 缺依赖/无 .env 都走同一处理
        check.skipped = True
        check.note(f"无法初始化数据库连接：{exc}")
        return check

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        check.skipped = True
        check.note("未设置 DATABASE_URL，跳过")
        return check

    try:
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            for name, generation_id in sorted(cfg.generation_ids.items()):
                cur.execute(
                    "select status, (select count(*) from indexed_chunks "
                    "where generation_id = %s::uuid) from index_generations "
                    "where id = %s::uuid",
                    (generation_id, generation_id),
                )
                row = cur.fetchone()
                if row is None:
                    check.fail(f"{name} 的代次 {generation_id[:8]} 在库里不存在")
                    continue
                status, chunks = row
                if status != "active":
                    check.fail(f"{name} 的代次状态为 {status}，不是 active")
                check.note(f"{name} {generation_id[:8]}… {status}，{chunks} 片段")

            cur.execute(
                "select count(*) from indexed_chunks where generation_id = any(%s::uuid[])",
                (list(cfg.generation_ids.values()),),
            )
            total = cur.fetchone()[0]
            if total != cfg.day04_chunks:
                check.fail(
                    f"两个代次合计 {total} 片段，配置写 day04.index_generations.chunks"
                    f"={cfg.day04_chunks}"
                )
    except Exception as exc:  # noqa: BLE001  # 连不上就是连不上，报清楚即可
        check.skipped = True
        check.note(f"数据库不可用：{type(exc).__name__}: {exc}")
        return check

    if check.ok:
        check.note(f"合计 {cfg.day04_chunks} 片段，与配置一致")
    return check


def check_extension(cfg: Baseline) -> Check:
    check = Check("ext", "pg_trgm 扩展版本")
    try:
        import psycopg

        import app.config  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        check.skipped = True
        check.note(f"无法初始化数据库连接：{exc}")
        return check

    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        check.skipped = True
        check.note("未设置 DATABASE_URL，跳过")
        return check

    try:
        with psycopg.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute("select extversion from pg_extension where extname = 'pg_trgm'")
            row = cur.fetchone()
    except Exception as exc:  # noqa: BLE001
        check.skipped = True
        check.note(f"数据库不可用：{type(exc).__name__}: {exc}")
        return check

    if row is None:
        check.fail("pg_trgm 扩展未安装（需执行 migrations/004_day03_trgm.sql）")
    elif row[0] != cfg.pg_trgm_version:
        check.fail(f"pg_trgm 版本 {row[0]}，配置写 {cfg.pg_trgm_version}")
    else:
        check.note(f"pg_trgm {row[0]}")
    return check


def run_all(skip_db: bool = False) -> tuple[Baseline, list[Check]]:
    cfg = load()
    checks = [
        check_config(cfg),
        check_dataset(cfg),
        check_corpus(cfg),
        check_results(cfg),
    ]
    if skip_db:
        for key, title in (
            ("db", "两个 active 代次与片段数"),
            ("ext", "pg_trgm 扩展版本"),
        ):
            skipped = Check(key, title, skipped=True)
            skipped.note("按 --skip-db 跳过")
            checks.append(skipped)
    else:
        checks.append(check_db(cfg))
        checks.append(check_extension(cfg))
    return cfg, checks


# ---------------------------------------------------------------------------
# 输出
# ---------------------------------------------------------------------------


def _print_table(cfg: Baseline, checks: list[Check]) -> None:
    print(
        f"baseline_config {cfg.version} · commit {cfg.commit_short} · "
        f"dataset {cfg.dataset_sha256[:12]}"
    )
    print()
    for index, check in enumerate(checks, start=1):
        print(f"[{check.status}] {index} {check.key:<8} {check.title}")
        for detail in check.details:
            print(f"          {detail}")
    print()

    passed = sum(1 for c in checks if c.status == "PASS")
    failed = sum(1 for c in checks if c.status == "FAIL")
    skipped = sum(1 for c in checks if c.status == "SKIP")
    tail = f"{passed}/{len(checks)} 通过"
    if skipped:
        tail += f"，{skipped} 跳过"
    if failed:
        tail += f"，{failed} 失败"
    print(tail)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="按 baseline_config.yaml 校验基线")
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument("--skip-db", action="store_true", help="不连数据库")
    parser.add_argument(
        "--strict", action="store_true", help="把 SKIP 也视为不通过（CI 用）"
    )
    args = parser.parse_args(argv)

    try:
        cfg, checks = run_all(skip_db=args.skip_db)
    except BaselineError as exc:
        print(f"[FAIL] 读取基线配置失败：{exc}", file=sys.stderr)
        return 2

    if args.json:
        print(
            json.dumps(
                {
                    "version": cfg.version,
                    "commit": cfg.commit_short,
                    "dataset_sha256": cfg.dataset_sha256,
                    "checks": [
                        {
                            "key": c.key,
                            "title": c.title,
                            "status": c.status,
                            "details": c.details,
                        }
                        for c in checks
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        _print_table(cfg, checks)

    failed = any(c.status == "FAIL" for c in checks)
    skipped = any(c.status == "SKIP" for c in checks)
    if failed or (args.strict and skipped):
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
