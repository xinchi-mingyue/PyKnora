#!/usr/bin/env bash
# 成员一 · 本地 CI
#
# 干什么用的：提交前先把"服务器上的 CI 会跑的东西"在本地跑一遍，
#   别等推上去才发现挂。**本地跑，不依赖 GitHub，也不碰 .github/ 目录。**
#
# 这一份是**成员一自己维护**的（文件名带 module1），只覆盖与成员一职责相关的检查：
#   认证层、授权层、契约一致性、越权测试。
#
# 用法：bash scripts/ci_module1.sh
set -uo pipefail

cd "$(dirname "$0")/.."

PASSED=0
FAILED=0
step() { printf '\n── %s ──\n' "$1"; }
ok()   { printf '  ✓ %s\n' "$1"; PASSED=$((PASSED+1)); }
bad()  { printf '  ✗ %s\n' "$1"; FAILED=$((FAILED+1)); }

step "1. 工具链"
if command -v uv >/dev/null 2>&1; then
    ok "uv $(uv --version 2>/dev/null | head -1)"
else
    bad "找不到 uv —— 见 README 第 5 节"
fi
ok "Python $(uv run python -V 2>/dev/null | awk '{print $2}')"

step "2. 依赖"
if uv sync --frozen >/dev/null 2>&1; then
    ok "依赖与 uv.lock 一致（uv sync --frozen 通过）"
else
    bad "依赖与 uv.lock 不一致 —— 跑 uv sync 后再试"
fi

step "3. 数据库"
if uv run python scripts/check_db.py >/dev/null 2>&1; then
    ok "9 张表齐全（scripts/check_db.py 通过）"
else
    bad "数据库不可用或表不齐 —— docker compose up -d 并导入 migrations/001_init.sql"
fi

step "4. 迁移脚本幂等性（静态检查，不实际执行）"
if grep -qE "CREATE TABLE( IF NOT EXISTS)?\s" migrations/001_init.sql \
   && ! grep -E "CREATE TABLE" migrations/001_init.sql | grep -qv "IF NOT EXISTS"; then
    ok "所有 CREATE TABLE 都带 IF NOT EXISTS，可重复执行"
else
    bad "迁移脚本里有不带 IF NOT EXISTS 的 CREATE TABLE —— 重复执行会报错"
fi

step "5. 契约一致性（成员一负责的约定）"
if uv run python scripts/check_contract_module1.py; then
    ok "契约 A4.1 / C2 / A3 全部符合"
else
    bad "契约一致性不通过 —— 详见上面的 ✗"
fi

step "6. 编译"
if uv run python -m compileall -q app tests scripts >/dev/null 2>&1; then
    ok "全部模块编译通过"
else
    bad "有模块编译不过"
fi

step "7. 测试"
TEST_OUT=$(uv run pytest -q 2>&1)
TEST_CODE=$?
echo "$TEST_OUT" | tail -3 | sed 's/^/  /'
if [ $TEST_CODE -eq 0 ]; then
    ok "pytest 通过"
else
    bad "pytest 未通过（退出码 $TEST_CODE）"
fi

step "结果"
printf '  通过 %d 项，失败 %d 项\n' "$PASSED" "$FAILED"
if [ "$FAILED" -eq 0 ]; then
    printf '\n本地 CI：全部通过 ✓ 可以提交了\n'
    exit 0
fi
printf '\n本地 CI：有失败项，先修好再提交\n'
exit 1
