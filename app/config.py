"""配置加载：把项目根目录 `.env` 里的键值补进 `os.environ`。

为什么需要这个文件：
    应用用 `os.environ.get("DATABASE_URL")` 读配置，但 `uv run uvicorn app.main:app`
    并不会自动加载 `.env`。结果是：`.env` 里明明填了，进程里却读不到，
    `get_db()` 直接抛 "未设置环境变量 DATABASE_URL"。

设计约定：
- **只补充、不覆盖**：已在进程环境里的变量优先（12 官方式的环境变量注入仍然生效）。
- 不引入第三方依赖（不装 python-dotenv），只支持最常见的 `KEY=VALUE` 与 `#` 注释。
- 本模块在 import 时立即生效，所以 db.py / auth/identity.py 只要 import 它即可。

启动方式因此不再需要 `--env-file`：
    uv run uvicorn app.main:app --port 8000

如果团队后来改用 `uv run --env-file .env ...`，本模块也不会冲突（setdefault 不会覆盖）。
"""

import os
from pathlib import Path

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"


def load_env_file(path: Path | None = None) -> int:
    """加载 .env，返回实际补进环境的键数量。

    已存在的键不覆盖；空行、`#` 开头的注释行、不含 `=` 的行直接跳过。
    值两端的引号会被去掉。
    """
    env_path = path or ENV_PATH
    if not env_path.exists():
        return 0

    added = 0
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if not key:
            continue
        if key not in os.environ:
            os.environ[key] = value
            added += 1
    return added


# import 即生效
load_env_file()
