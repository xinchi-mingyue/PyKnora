"""证据门控 EV-01～EV-04（规则版，成员四 M4-1）。

约定：
- 这些用例**不需要数据库**：门控是纯函数，输入是检索候选（dict），输出是判定。
- EV-03 是**已知缺口**：语义充分性判别器未接入，规则层拦不住「证据讲的是外部顾问、
  问的是公司员工」。用例故意断言"放行"，把这个边界钉住，避免汇报时写成"已实现"。
"""

from app.services import evidence


def _hit(text: str, score: float | None = None, version: str = "ver-1") -> dict:
    return {
        "kb_id": "kb-1",
        "workspace_id": "ws-1",
        "chunk_id": "chunk-1",
        "document_id": "doc-1",
        "document_version_id": version,
        "document_name": "差旅报销制度",
        "content": text,
        "source_position": '{"char_start": 0, "char_end": 10}',
        "score": score,
    }


# ---------------------------------------------------------------- EV-01


def test_ev01_direct_evidence_is_supported():
    """有直接支持的有效片段 → 通过门控，进入生成。"""
    decision = evidence.gate(
        [_hit("员工出差住宿上限为每晚 600 元。", score=0.82)],
        "公司员工出差住宿的报销上限是多少元？",
    )
    assert decision.decision == evidence.SUPPORTED
    assert decision.reason == "EVIDENCE_OK"
    assert decision.allowed is True
    assert decision.supporting == (1,)


def test_ev01_date_question_with_date_evidence():
    decision = evidence.gate(
        [_hit("公司成立于 2005 年 3 月 18 日。", score=0.9)],
        "公司成立于什么时候？",
    )
    assert decision.decision == evidence.SUPPORTED


# ---------------------------------------------------------------- EV-02


def test_ev02_relevant_but_no_key_fact_is_insufficient():
    """只有主题相关、没有关键事实（金额）→ INSUFFICIENT，不输出结论。"""
    decision = evidence.gate(
        [_hit("员工年度薪金收入由基础工资、岗位工资、年功工资等构成。", score=0.7)],
        "员工每月发薪金额是多少？",
    )
    assert decision.decision == evidence.INSUFFICIENT
    assert decision.reason == "MISSING_KEY_FACT"
    assert decision.allowed is False


def test_ev02b_question_names_a_number_missing_from_evidence():
    """问句点名 500 元，但证据里只有 600 元 → 关键事实缺失。"""
    decision = evidence.gate(
        [_hit("员工出差住宿上限为每晚 600 元。", score=0.8)],
        "住宿上限是 500 元吗？",
    )
    assert decision.decision == evidence.INSUFFICIENT
    assert decision.reason == "MISSING_KEY_FACT"


# ---------------------------------------------------------------- EV-03（已知缺口）


def test_ev03_object_mismatch_is_not_caught_by_rules():
    """已知缺口：证据说的是"外部顾问"，问的是"公司员工"，规则层仍会放行。

    这条断言是**故意**的：它证明当前只有规则门控；语义充分性判别器（讲师 §6.3）
    上线后，应把本用例改成 INSUFFICIENT，并在 06 报告里同步。

    2026-12-04 补充：试过用本机向量模型做判别，实测分不开——问题与证据的最大余弦相似度
    在拒答题（0.675～0.711）与回答题（0.579～0.818）之间完全交织，任何阈值都会大量误拒。
    依据见 eval/results/day05_semantic_gate_probe.json，所以缺口保留、用例不改。
    """
    decision = evidence.gate(
        [_hit("外部顾问的住宿按每晚 800 元报销。", score=0.5)],
        "公司员工出差住宿的报销上限是多少元？",
    )
    assert decision.decision == evidence.SUPPORTED


# ---------------------------------------------------------------- EV-04


def test_ev04_conflicting_versions_are_flagged():
    """问句点名两个数，两个数分散在互斥片段里 → CONFLICTING，不擅自选一个。"""
    decision = evidence.gate(
        [
            _hit("v1：住宿上限为每晚 500 元。", score=0.8, version="ver-1"),
            _hit("v2：住宿上限为每晚 600 元。", score=0.79, version="ver-2"),
        ],
        "当前有效的住宿报销上限是 500 元还是 600 元？",
    )
    assert decision.decision == evidence.CONFLICTING
    assert decision.reason == "VERSION_CONFLICT"
    assert decision.allowed is False


def test_ev04_same_fragment_holds_both_numbers_is_supported():
    """同一片段里两个数都有（例如变更说明写了"从 500 调到 600"）→ 不算冲突。"""
    decision = evidence.gate(
        [_hit("v2 将住宿上限从 500 元调整为 600 元。", score=0.8)],
        "住宿上限从 500 元变成多少了？",
    )
    assert decision.decision == evidence.SUPPORTED


# ---------------------------------------------------------------- FS-03（Q31）


def test_fs03_existence_question_without_affirmative_is_insufficient():
    """05 的 FS-03：证据只"提到"班车，没有"提供/免费"，不能回答"有没有提供"。"""
    text = "领办公用品、使用办公设备、用餐、搭乘班车等，新员工都可咨询入职引导人。"
    decision = evidence.gate(
        [_hit(text, score=0.42)], "公司有没有为员工提供免费的上下班班车？"
    )
    assert decision.decision == evidence.INSUFFICIENT
    assert decision.reason == "MISSING_KEY_FACT"
    assert decision.allowed is False


def test_fs03_affirmative_evidence_passes():
    """同一问句，证据真的写了"提供免费班车"→ 放行。"""
    decision = evidence.gate(
        [_hit("公司为员工提供免费班车，工作日早晚各一班。", score=0.8)],
        "公司有没有为员工提供免费的上下班班车？",
    )
    assert decision.decision == evidence.SUPPORTED


def test_yes_no_question_without_affirmative_is_insufficient():
    """以"吗"结尾的判断题同样要求肯定谓词。"""
    decision = evidence.gate(
        [_hit("班车事项可咨询入职引导人。", score=0.5)], "员工可以坐班车吗？"
    )
    assert decision.decision == evidence.INSUFFICIENT
    assert decision.reason == "MISSING_KEY_FACT"


# ---------------------------------------------------------------- 无候选 / 低分


def test_no_hits_is_insufficient():
    decision = evidence.gate([], "员工每月几号发薪？")
    assert decision.decision == evidence.INSUFFICIENT
    assert decision.reason == "NO_EVIDENCE"


def test_low_score_is_insufficient_when_threshold_given():
    decision = evidence.gate(
        [_hit("员工出差住宿上限为每晚 600 元。", score=0.21)],
        "住宿上限是多少元？",
        threshold=0.5,
    )
    assert decision.decision == evidence.INSUFFICIENT
    assert decision.reason == "LOW_SCORE"


def test_score_threshold_reads_env(monkeypatch):
    """阈值来自 EVIDENCE_MIN_SCORE；未配置时不按分数拦（M3-1 上线前保持关闭）。"""
    hit = [_hit("员工出差住宿上限为每晚 600 元。", score=0.21)]
    question = "住宿上限是多少元？"

    monkeypatch.delenv("EVIDENCE_MIN_SCORE", raising=False)
    assert evidence.gate(hit, question).decision == evidence.SUPPORTED

    monkeypatch.setenv("EVIDENCE_MIN_SCORE", "0.5")
    assert evidence.gate(hit, question).reason == "LOW_SCORE"


def test_invalid_threshold_env_is_ignored(monkeypatch):
    monkeypatch.setenv("EVIDENCE_MIN_SCORE", "not-a-number")
    assert evidence.min_score() is None


def test_keyword_mode_hits_without_score_skip_threshold():
    """keyword 模式没有 score，不能因为"没分"就一律拒答。"""
    assert evidence.min_score() is None
    decision = evidence.gate(
        [_hit("员工出差住宿上限为每晚 600 元。")],
        "住宿上限是多少元？",
        threshold=0.9,
    )
    assert decision.decision == evidence.SUPPORTED


# ---------------------------------------------------------------- 阈值校准（离线数据）


def _fusion_cases(behavior: str) -> list[tuple[str, float]]:
    """从评测快照里取某类题目的 top1 分数（不需要数据库）。"""
    import json
    from pathlib import Path

    path = (
        Path(__file__).resolve().parents[1]
        / "eval"
        / "results"
        / "candidate_fusion.json"
    )
    data = json.loads(path.read_text(encoding="utf-8"))
    return [
        (case["id"], float(case["retrieved"][0]["score"]))
        for case in data["cases"]
        if case["expected_behavior"] == behavior and case.get("retrieved")
    ]


def test_threshold_013_does_not_hurt_any_answer_question():
    """0.13 是按 fusion 基线校准的下限：35 条 answer 一条都不能误伤。

    数据来自 `eval/results/candidate_fusion.json`（提交 65c2308，45 题）。
    如果团队重跑覆盖了该文件，分数会变，本用例会失败并提醒重新校准——刻意如此。
    """
    answers = _fusion_cases("answer")
    assert len(answers) == 35
    lost = [cid for cid, score in answers if score < 0.13]
    assert lost == [], f"阈值 0.13 会误伤答案题：{lost}"


def test_threshold_013_filters_the_two_weakest_abstain_cases():
    """0.13 能拦掉 Q31/Q35 两条最弱的 abstain；其余三条要靠规则/语义。"""
    weak = {cid for cid, score in _fusion_cases("abstain") if score < 0.13}
    assert weak == {"Q31", "Q35"}
