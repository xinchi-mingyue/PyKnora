"""配置加载的单元测试。

背景：应用用 os.environ 读 DATABASE_URL / AUTH_SECRET，而 `uv run uvicorn` 不会自动
加载 .env。app/config.py 负责把 .env 补进环境。这里测它本身的行为，不依赖真实的 .env。

回归场景：
- 之前 get_db() 在 .env 存在时仍抛 "未设置 DATABASE_URL"，就是因为没人加载 .env。
"""

import os

from app.config import load_env_file


def test_load_env_file_sets_missing_keys(tmp_path):
    env = tmp_path / ".env"
    env.write_text(
        "# 注释行\n"
        "\n"
        "PYKNORA_TEST_A=hello\n"
        "PYKNORA_TEST_B='quoted'\n",
        encoding="utf-8",
    )

    added = load_env_file(env)

    assert added == 2
    assert os.environ["PYKNORA_TEST_A"] == "hello"
    assert os.environ["PYKNORA_TEST_B"] == "quoted"  # 引号被去掉

    for key in ("PYKNORA_TEST_A", "PYKNORA_TEST_B"):
        os.environ.pop(key, None)


def test_load_env_file_does_not_override_existing(tmp_path, monkeypatch):
    monkeypatch.setenv("PYKNORA_TEST_C", "from-process")

    env = tmp_path / ".env"
    env.write_text("PYKNORA_TEST_C=from-file\n", encoding="utf-8")

    added = load_env_file(env)

    assert added == 0
    assert os.environ["PYKNORA_TEST_C"] == "from-process"


def test_load_env_file_missing_file_is_noop(tmp_path):
    assert load_env_file(tmp_path / "不存在.env") == 0


def test_database_url_available_after_import():
    """导入 app.db 后应当能拿到 DATABASE_URL（来自 .env 或真实环境变量）。"""
    import app.db  # noqa: F401

    assert os.environ.get("DATABASE_URL"), (
        "DATABASE_URL 未加载：检查 app/config.py 是否被 import，或本地 .env 是否存在"
    )
