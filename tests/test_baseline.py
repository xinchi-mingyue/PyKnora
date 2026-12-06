"""eval/baseline.py 的自测：证明它真能抓到不一致。

为什么这个文件必须存在
    一个永远返回 PASS 的校验器比没有校验器更糟——它给出虚假的安全感，还让人
    以为「基线已复核过」。这类工具的典型失败方式是：读取逻辑悄悄退化（正则改
    坏了、键名变了、异常被吞了），然后所有检查恒真。所以这里不只测「正常配置
    能过」，重点在六组篡改都必须被捕获。

    篡改一律用 dataclasses.replace 构造，不碰任何真实文件——测试跑完，
    eval/ 下的东西一个字节都不变。
"""

from __future__ import annotations

import dataclasses
import os
import re
from pathlib import Path

import pytest

from eval import baseline as bl


@pytest.fixture(scope="module")
def cfg() -> bl.Baseline:
    return bl.load()


# ---------------------------------------------------------------------------
# 正向：真实配置的静态检查应全过
# ---------------------------------------------------------------------------


def test_real_config_passes_static_checks(cfg: bl.Baseline) -> None:
    """真实配置下四条静态检查全绿，且每条都带说明（不是空 details）。"""
    checks = [
        bl.check_config(cfg),
        bl.check_dataset(cfg),
        bl.check_corpus(cfg),
        bl.check_results(cfg),
    ]
    for check in checks:
        assert check.status == "PASS", f"{check.key}: {check.details}"
        assert check.details, f"{check.key} 通过了却没有任何说明，不像真的跑过"


def test_config_version_is_current(cfg: bl.Baseline) -> None:
    """配置升版时这个断言会红——提醒同步 baseline.py 的抽取规则。"""
    assert cfg.version == "v1.3"


# ---------------------------------------------------------------------------
# 负向：六组篡改必须被捕获
# ---------------------------------------------------------------------------


def test_detects_dataset_tamper(cfg: bl.Baseline) -> None:
    """数据集哈希改一位，必须判 FAIL。"""
    bad = dataclasses.replace(cfg, dataset_sha256="0" * 64)
    check = bl.check_dataset(bad)
    assert check.status == "FAIL"
    assert "sha256 不符" in check.details[0]


def test_detects_breakdown_drift(cfg: bl.Baseline) -> None:
    """breakdown 少一道题，必须判 FAIL（和 != total）。"""
    bad = dataclasses.replace(
        cfg, breakdown={"answer": cfg.breakdown["answer"] - 1, "deny": 5, "abstain": 5}
    )
    check = bl.check_config(bad)
    assert check.status == "FAIL"
    assert any("breakdown 之和" in d for d in check.details)


def test_detects_topk_drift(cfg: bl.Baseline) -> None:
    """day04.top_k 与 retrieval.top_k 不一致，必须判 FAIL。

    这是 v1.2 注释里「改一处必须改两处」的地方，原靠人眼盯。
    """
    bad = dataclasses.replace(cfg, day04_top_k=cfg.top_k + 1)
    check = bl.check_config(bad)
    assert check.status == "FAIL"
    assert any("day04.top_k" in d for d in check.details)


def test_detects_missing_corpus_file(cfg: bl.Baseline) -> None:
    """语料清单里写了个不存在的文件，必须判 FAIL。"""
    bad = dataclasses.replace(cfg, corpus=(("不存在的文件.md", cfg.corpus[0][1]),))
    check = bl.check_corpus(bad)
    assert check.status == "FAIL"
    assert any("缺文件" in d for d in check.details)


def test_detects_foreign_result_file(cfg: bl.Baseline) -> None:
    """指向 must_not_cite 那份结果，必须判 FAIL。

    baseline_keyword.json 的 meta.commit 是 1d1148a、dataset sha 也不同，
    配置里把它的排除理由写成了一段散文——这里证明那段散文是可机械验证的。
    """
    bad = dataclasses.replace(cfg, result_files=("eval/results/baseline_keyword.json",))
    check = bl.check_results(bad)
    assert check.status == "FAIL"
    assert any("commit=1d1148a" in d for d in check.details)


def test_detects_chunk_count_drift(cfg: bl.Baseline) -> None:
    """片段总数改掉必须 FAIL。"""
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("无 DATABASE_URL，跳过数据库分支")

    bad = dataclasses.replace(cfg, day04_chunks=cfg.day04_chunks + 1)
    check = bl.check_db(bad)
    assert check.status == "FAIL", f"片段数不符未被捕获：{check.status}"


def test_db_unreachable_marks_skip_not_pass(
    cfg: bl.Baseline, monkeypatch: pytest.MonkeyPatch
) -> None:
    """连不上库时只允许 SKIP，不许 PASS。

    旧实现里「连不上」与「数不对」都可能被当成没问题——前者会静默返回空。
    这里用打桩制造异常，不去真连一个不可达端口：那样在 Windows 上要等满
    连接超时，单个用例能把整个测试套件拖慢两分钟。
    """
    import psycopg

    monkeypatch.setenv("DATABASE_URL", "postgresql://stub@stub/stub")

    def _refuse(*args, **kwargs):
        raise psycopg.OperationalError("模拟连接失败")

    monkeypatch.setattr(psycopg, "connect", _refuse)
    check = bl.check_db(cfg)
    assert check.status == "SKIP", "连不上库时不能判 PASS"
    assert any("不可用" in d for d in check.details)


# ---------------------------------------------------------------------------
# 读取器：键缺失时必须报错，不能返回空
# ---------------------------------------------------------------------------


def test_load_rejects_missing_section(tmp_path: Path) -> None:
    """缺顶级段的配置必须抛 BaselineError。"""
    path = tmp_path / "bad.yaml"
    path.write_text("meta:\n  version: v9\n", encoding="utf-8")
    with pytest.raises(bl.BaselineError, match="缺少顶级段"):
        bl.load(path)


def test_load_rejects_renamed_key(tmp_path: Path) -> None:
    """段在但键被改名，必须指出缺哪个键，而不是抽到空串继续跑。

    做法是拿真实配置做最小篡改，只把头一个 version 键改名——这样其它段都
    完好，能确定报错点就是那个键，而不是被前面的缺失段提前挡住。
    """
    text = bl.CONFIG.read_text(encoding="utf-8")
    broken, count = re.subn(
        r"^\s+version:\s*\S+\s*$", "  ver: v0", text, count=1, flags=re.MULTILINE
    )
    assert count == 1, "配置里没有可改名的 version 键，本用例需要同步更新"

    path = tmp_path / "renamed.yaml"
    path.write_text(broken, encoding="utf-8")
    with pytest.raises(bl.BaselineError, match="meta.version"):
        bl.load(path)
