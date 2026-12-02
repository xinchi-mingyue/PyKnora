"""AUTH-11 就绪清单：现在能不能真测"旧代次读受限文档被拒"。

用法
    python scripts/check_auth11_ready.py

它为什么不是一个测试
    脚本红了不会让 CI 红，绿也不会让 CI 绿 —— 它只输出事实。pytest 里那三条
    HTTP 用例依赖 `require()` 与两个端点，把"依赖没就绪"写成 failed 会污染
    别人；写成 passed 会是假证据；只有 SKIPPED 是诚实的。本脚本负责把 SKIPPED
    背后的原因摊开给成员四/五看，并回答"04 报告现在能不能填"。

它查四件事
    1. require() 真的会拒绝吗 —— 行为探针，不读源码。拿 A 的身份撞 B 的工作区，
       期望 403/404。桩实现会直接放行。
    2. POST .../search 在不在 openapi 里
    3. GET /citations/{cid} 在不在 openapi 里
    4. 库里有没有 retired 代次 —— AUTH-11 的前提是"真的发生过一次切换"

退出码
    0  四项全绿，可以真跑、可以填 04
    2  有未就绪项（打印逐条原因与责任人）

不写库、不提交、不修改任何文件。
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

OK = "[OK]"
NO = "[--]"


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


def check_require() -> tuple[bool, str]:
    """行为探针：A 的身份对 B 的工作区执行 read，require() 拦不拦。"""
    from app.auth.identity import Principal
    from app.auth.policy import require

    user_a = "aaaa0000-0000-4000-8000-000000000001"
    workspace_b = "11111111-1111-4111-8111-000000000002"

    async def probe():
        try:
            await require(Principal(user_id=user_a), workspace_b, "read")
        except Exception as exc:  # noqa: BLE001 —— 探针就是要看它抛什么
            code = getattr(exc, "status_code", None)
            if code in (403, 404):
                return True, f"拒绝了（{code}）"
            return False, f"抛了非鉴权异常：{type(exc).__name__}: {exc}"
        return False, "放行了 —— 仍是桩，没有查 memberships"

    return asyncio.run(probe())


def check_routes() -> tuple[bool, bool]:
    from app.main import app

    paths = list(app.openapi()["paths"].keys())
    has_search = any(p.endswith("/search") for p in paths)
    has_citation = any(p.startswith("/citations/{") for p in paths)
    print(f"     当前路由：{paths}")
    return has_search, has_citation


def check_retired_generation() -> tuple[bool, str]:
    """库里是否真的存在 retired 代次 —— AUTH-11 只在"切换过"之后才成立。"""
    dsn = _dsn()
    if not dsn:
        return False, "读不到 DATABASE_URL（.env 缺失或没设环境变量）"

    try:
        import psycopg

        with (
            psycopg.connect(dsn, connect_timeout=3) as conn,
            conn.cursor() as cur,
        ):
            cur.execute(
                "SELECT count(*) FROM index_generations WHERE status = 'retired'"
            )
            n = cur.fetchone()[0]
    except Exception as exc:  # noqa: BLE001
        return False, f"连库失败：{type(exc).__name__}: {exc}"

    if n == 0:
        return False, "库里没有 retired 代次 —— 还没跑过切换，AUTH-11 无对象"
    return True, f"有 {n} 个 retired 代次"


def main() -> int:
    print("AUTH-11 就绪清单")
    print("=" * 64)

    print("1. require() 会不会拒绝（A 的身份 → B 的工作区）")
    req_ok, req_msg = check_require()
    print(f"   {OK if req_ok else NO} {req_msg}")
    print("      负责人：成员一（app/auth/policy.py）")

    print("2. 检索与引用端点")
    has_search, has_citation = check_routes()
    print(f"   {OK if has_search else NO} POST .../search")
    print(f"   {OK if has_citation else NO} GET  /citations/{{cid}}")
    print("      负责人：成员四（app/api/search.py、app/api/citations.py）")

    print("3. 数据前提：库里有没有 retired 代次")
    retired_ok, retired_msg = check_retired_generation()
    print(f"   {OK if retired_ok else NO} {retired_msg}")
    print("      负责人：成员三（跑一次 activate 就有；T3-16 脚本尚未落地）")

    print("=" * 64)
    blocking = [
        name
        for name, ok in (
            ("require()", req_ok),
            ("/search", has_search),
            ("/citations/{cid}", has_citation),
            ("retired 代次", retired_ok),
        )
        if not ok
    ]

    if blocking:
        print(
            f"结论：AUTH-11 现在测不了，阻塞项 {len(blocking)} 个 —— {', '.join(blocking)}"
        )
        print("      04 报告 AUTH-11 行只能写「未执行」，不许写「预期通过」。")
        print("      数据层证据（旧代次数据是否构成旁路）不受影响，已在")
        print("      pytest tests/test_auth11.py 里真跑。")
        return 2

    print("结论：四项全绿。可以真跑 HTTP 三条用例，也可以填 04 报告。")
    print("      跑法：pytest tests/test_auth11.py -q")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
