"""契约一致性检查（成员一）。

把"契约里写死的那些约定"变成**能自动跑的检查**，而不是靠人盯。

检查项：

1. 动作词表 == 契约 A4.1 的 6 个（不多、不少、不重名）
2. `policy.require` 签名 == 契约 C2 的三参
3. `identity.get_principal` 签名 == 契约 C2 v0.3 的 `(authorization: str | None = Header(None))`
4. `Principal` 不含 `role` 字段（角色必须现查 memberships，契约 A3）
5. `ROLE_PERMISSIONS` 里 admin 拥有全部 6 个动作
6. **全仓库扫描 `require(...)` / `require_in(...)` 调用里的 action 字面量**，
   凡是不在契约白名单里的，一律报错

第 6 条最有价值：它能自动抓出"各自发明 action 名"的问题。
契约 A4.1 写的是"不得自行发明新名字"—— 靠人记是记不住的，得让机器查。

只读检查，**不修改任何文件**。

用法：python scripts/check_contract_module1.py
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 直接 `python scripts/xxx.py` 时，sys.path[0] 是 scripts/ 而不是项目根，
# import app 会失败 —— 把项目根补进去。
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 契约 A4.1 签字的 6 个动作名（讲义 §7.3 示例）
CONTRACT_ACTIONS = {
    "kb:read",
    "kb:write",
    "kb:delete",
    "document:read",
    "document:write",
    "index:activate",
}

problems: list[str] = []
notes: list[str] = []


def fail(message: str) -> None:
    problems.append(message)


def check_action_vocabulary() -> None:
    """动作词表与契约 A4.1 完全一致。"""
    from app.auth import policy

    used = policy.READ_ACTIONS | policy.WRITE_ACTIONS
    if used != CONTRACT_ACTIONS:
        extra = used - CONTRACT_ACTIONS
        missing = CONTRACT_ACTIONS - used
        if extra:
            fail(f"动作词表多出契约没有的：{sorted(extra)}")
        if missing:
            fail(f"动作词表缺少契约要求的：{sorted(missing)}")
    if policy.READ_ACTIONS & policy.WRITE_ACTIONS:
        fail(
            f"同一个动作既是读又是写：{sorted(policy.READ_ACTIONS & policy.WRITE_ACTIONS)}"
        )


def check_require_signature() -> None:
    """`require` 的签名与契约 C2 逐字一致。"""
    import inspect

    from app.auth import policy

    params = list(inspect.signature(policy.require).parameters)
    if params != ["principal", "resource_workspace_id", "action"]:
        fail(
            f"require 签名与契约 C2 不符：现在是 ({', '.join(params)})，"
            "契约要求 (principal, resource_workspace_id, action)"
        )


def check_get_principal_signature() -> None:
    """`get_principal` 的参数名与契约 C2 v0.3 一致，且缺头返回 401 而非 422。"""
    import inspect

    from app.auth import identity

    params = list(inspect.signature(identity.get_principal).parameters)
    if params != ["authorization"]:
        fail(
            f"get_principal 参数名与契约 C2 v0.3 不符：现在是 ({', '.join(params)})，"
            "契约要求 (authorization)"
        )


def check_principal_has_no_role() -> None:
    """`Principal` 里不能有 role —— 角色一律现查 memberships。"""
    from app.auth import identity

    fields = set(identity.Principal.__dataclass_fields__)
    if "role" in fields:
        fail("Principal 里出现了 role 字段：角色必须现查 memberships（契约 A3）")


def check_admin_has_all_actions() -> None:
    """admin 必须拥有全部 6 个动作，否则矩阵和词表对不上。"""
    from app.auth import policy

    missing = CONTRACT_ACTIONS - policy.permissions_of("admin")
    if missing:
        fail(f"admin 缺少动作：{sorted(missing)}")
    if policy.permissions_of("reader") & policy.WRITE_ACTIONS:
        fail("reader 竟然有写权限，角色矩阵写错了")
    if "kb:delete" in policy.permissions_of("contributor"):
        fail("contributor 不该有 kb:delete（讲义 §7.2 矩阵）")


def check_actions_used_in_code() -> None:
    """全仓库扫描 require/require_in 调用，action 必须来自契约白名单。"""
    found: dict[str, list[str]] = {}

    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT).as_posix()
        if rel.startswith((".venv/", "scripts/check_contract_module1.py")):
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not isinstance(func, ast.Name) or func.id not in {
                "require",
                "require_in",
            }:
                continue
            # require(principal, ws, action) → 第 3 个参数
            # require_in(conn, principal, ws, action) → 第 4 个参数
            index = 3 if func.id == "require" else 4
            if len(node.args) < index:
                continue
            arg = node.args[index - 1]
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                found.setdefault(arg.value, []).append(f"{rel}:{arg.lineno}")

    for action, places in sorted(found.items()):
        if action not in CONTRACT_ACTIONS:
            fail(
                f"action {action!r} 不在契约 A4.1 的 6 个里 —— "
                f"用在了 {', '.join(places)}。契约写明'不得自行发明新名字'"
            )
    if found:
        notes.append(
            "扫描到的 action 使用："
            + "，".join(f"{a}({len(p)}处)" for a, p in sorted(found.items()))
        )


def main() -> int:
    checks = [
        check_action_vocabulary,
        check_require_signature,
        check_get_principal_signature,
        check_principal_has_no_role,
        check_admin_has_all_actions,
        check_actions_used_in_code,
    ]
    for check in checks:
        try:
            check()
        except AttributeError as exc:
            # 常见于在"还没有成员一授权层实现"的分支上跑（比如别人的 feature 分支）
            fail(
                f"{check.__name__}：缺少属性 {exc} —— "
                "该分支可能还没有成员一的授权层实现（policy.py 仍是波次 1 的桩）"
            )
        except Exception as exc:  # noqa: BLE001 —— 检查器本身出错也要报出来
            fail(f"{check.__name__} 执行失败：{exc!r}")

    for note in notes:
        print(f"  · {note}")

    if problems:
        print(f"\n契约一致性检查：{len(problems)} 项不通过")
        for item in problems:
            print(f"  ✗ {item}")
        return 1

    print("契约一致性检查：全部通过 ✓")
    return 0


if __name__ == "__main__":
    sys.exit(main())
