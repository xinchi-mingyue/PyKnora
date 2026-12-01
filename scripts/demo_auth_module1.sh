#!/usr/bin/env bash
# 成员一 · 认证层与授权层演示脚本（评审用）
#
# 演示讲义 §10.3 要求的"服务端如何识别用户、如何判断资源属于哪个工作区"，
# 覆盖讲义 §8.2 的越权场景：
#   1. 不带凭据            → 401
#   2. 合法签名令牌        → 200
#   3. 裸 users.id 当令牌  → 401   ← 契约 v0.3 新增禁令的现场证明
#   4. A 成员读 A          → 200
#   5. A 成员读 B（跨区）  → 404   ← 契约 A2：读取无权统一 404，不泄露存在性
#   6. reader 写 B         → 403   ← 契约 A2：写操作越权 403
#
# 前置：数据库已起（docker compose up -d），已导入 migrations/001_init.sql，
#       且 tests/conftest.py 的夹具已把 A/B 工作区与三个用户写进库。
#
# 用法：bash scripts/demo_auth_module1.sh
set -uo pipefail

cd "$(dirname "$0")/.."
PORT=8011
WORKSPACE_A=11111111-1111-4111-8111-000000000001
WORKSPACE_B=11111111-1111-4111-8111-000000000002
USER_A=aaaa0000-0000-4000-8000-000000000001
USER_B=bbbb0000-0000-4000-8000-000000000001

TMP_APP="_demo_auth_app.py"
cleanup() {
    [ -n "${SERVER_PID:-}" ] && kill "$SERVER_PID" 2>/dev/null
    rm -f "$TMP_APP"
}
trap cleanup EXIT

# ---- 临时端点：把认证与授权挂到真实路由上（演示完即删，不进仓库）----
cat > "$TMP_APP" <<'PY'
from fastapi import APIRouter, Depends
from psycopg import Connection

from app.auth.identity import Principal, get_principal
from app.auth.policy import require
from app.db import get_db
from app.main import app

router = APIRouter()


@router.get("/demo/principal")
async def whoami(principal: Principal = Depends(get_principal)):
    return {"user_id": principal.user_id}


@router.get("/demo/kb-read/{wid}")
async def kb_read(wid: str, principal: Principal = Depends(get_principal),
                  conn: Connection = Depends(get_db)):
    await require(principal, wid, "kb:read")
    return {"workspace_id": wid, "action": "kb:read", "result": "allowed"}


@router.post("/demo/kb-write/{wid}")
async def kb_write(wid: str, principal: Principal = Depends(get_principal),
                   conn: Connection = Depends(get_db)):
    await require(principal, wid, "kb:write")
    return {"workspace_id": wid, "action": "kb:write", "result": "allowed"}


app.include_router(router)
PY

echo "启动演示服务（端口 $PORT）..."
uv run uvicorn "${TMP_APP%.py}:app" --port "$PORT" --log-level warning &
SERVER_PID=$!

for _ in $(seq 1 30); do
    curl -s -o /dev/null "http://127.0.0.1:$PORT/health" && break
    sleep 1
done

issue() { uv run python -c "
from app.auth.identity import issue_token
print(issue_token('$1'))" 2>/dev/null | tail -1; }

TOKEN_A=$(issue "$USER_A")
TOKEN_B=$(issue "$USER_B")

show() { printf '%-34s %s\n' "$1" "$2"; }

echo
echo "════ 认证层：服务端怎么认出你是你 ════"
show "1) 不带 Authorization" \
     "$(curl -s -w ' [HTTP=%{http_code}]' "http://127.0.0.1:$PORT/demo/principal")"
show "2) 带合法签名令牌" \
     "$(curl -s -w ' [HTTP=%{http_code}]' -H "Authorization: Bearer $TOKEN_A" "http://127.0.0.1:$PORT/demo/principal")"
show "3) 裸 users.id 当令牌" \
     "$(curl -s -w ' [HTTP=%{http_code}]' -H "Authorization: Bearer $USER_A" "http://127.0.0.1:$PORT/demo/principal")"
show "3b) 篡改签名的令牌" \
     "$(curl -s -w ' [HTTP=%{http_code}]' -H "Authorization: Bearer ${TOKEN_A%?}0" "http://127.0.0.1:$PORT/demo/principal")"

echo
echo "════ 授权层：服务端怎么判断你能不能看 ════"
show "4) A 成员读 A 工作区" \
     "$(curl -s -w ' [HTTP=%{http_code}]' -H "Authorization: Bearer $TOKEN_A" "http://127.0.0.1:$PORT/demo/kb-read/$WORKSPACE_A")"
show "5) A 成员读 B 工作区（跨区）" \
     "$(curl -s -w ' [HTTP=%{http_code}]' -H "Authorization: Bearer $TOKEN_A" "http://127.0.0.1:$PORT/demo/kb-read/$WORKSPACE_B")"
show "6) B 的 reader 写 B 工作区" \
     "$(curl -s -w ' [HTTP=%{http_code}]' -X POST -H "Authorization: Bearer $TOKEN_B" "http://127.0.0.1:$PORT/demo/kb-write/$WORKSPACE_B")"

echo
echo "预期：1=401  2=200  3=401  3b=401  4=200  5=404  6=403"
echo "（3 与 3b 证明令牌不可伪造；5 证明跨工作区读不到且不泄露存在性；6 证明角色不够就写不了）"
