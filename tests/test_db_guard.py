"""共享库防呆：目标恰好是 `pyknora` 时拒绝，其余放行，CI 例外。

这条检查守的是一次真实事故（见 tests/db_guard.py 顶部说明），
所以用例直接拿当时的连接串形态来验，不构造花哨的输入。
"""

import pytest

from tests import db_guard


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://postgres:pyknora123@localhost:5433/pyknora",  # .env 里的原样
        "postgresql://postgres:pw@127.0.0.1:5432/pyknora?sslmode=disable",
        "host=localhost dbname=pyknora user=postgres",
        "postgresql://postgres/pyknora/",
    ],
)
def test_shared_database_is_refused(dsn):
    assert db_guard.refusal_reason(dsn, is_ci=False) is not None


@pytest.mark.parametrize(
    "dsn",
    [
        "postgresql://postgres:pyknora123@localhost:5433/pyknora_test",
        "postgresql://postgres:pyknora123@localhost:5433/pyknora_day04demo",
        "postgresql://postgres:pyknora123@localhost:5433/pyknora_test_gwz",
        "postgresql://postgres:pw@localhost:5432/PyKnora",  # 只拦完全同名，大小写不同不算
        "host=localhost dbname=pyknora_test",
        "",
    ],
)
def test_isolated_databases_are_allowed(dsn):
    assert db_guard.refusal_reason(dsn, is_ci=False) is None


def test_ci_is_allowed_even_though_its_database_is_called_pyknora():
    dsn = "postgresql://postgres:pyknora123@localhost:5432/pyknora"
    assert db_guard.refusal_reason(dsn, is_ci=True) is None


def test_ci_exception_depends_on_github_actions_variable(monkeypatch):
    dsn = "postgresql://postgres:pw@localhost:5432/pyknora"
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    assert db_guard.refusal_reason(dsn) is not None  # 本机：没有这个变量，照样拒绝
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    assert db_guard.refusal_reason(dsn) is None


def test_refusal_message_tells_how_to_fix(monkeypatch):
    # 必须先清掉 CI 变量：CI 里保险按设计放行，这条用例要验的是"拒绝时的提示"。
    # 不清的话它在 CI 上必然失败（2026-12-04 第一次提交就是这样挂的）。
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(RuntimeError) as excinfo:
        db_guard.assert_not_shared_db("postgresql://postgres:pw@localhost:5433/pyknora")
    message = str(excinfo.value)
    assert "共享库" in message
    assert "pyknora_test" in message  # 给出可直接照抄的修法
