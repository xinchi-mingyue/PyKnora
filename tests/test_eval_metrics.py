"""评测指标函数的边界值。"""

from eval.run_eval import percentile, precision_at_k, recall_at_k


def test_recall_returns_none_without_facts():
    assert recall_at_k(["a"], []) is None


def test_recall_counts_facts_across_top_k():
    snippets = ["每月 15 日发放工资", "其他内容"]
    assert recall_at_k(snippets, ["每月15日"]) == 1.0
    assert recall_at_k(snippets, ["每月15日", "不存在的数字"]) == 0.5


def test_precision_handles_empty():
    assert precision_at_k([]) == 0.0
    assert precision_at_k([True, False, True]) == 2 / 3


def test_percentile_edges():
    assert percentile([], 0.95) == 0.0
    assert percentile([10.0], 0.95) == 10.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 0.5) == 2.0
