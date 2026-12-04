"""Day03/Day04 运行记录接口：查询状态、取消。

Day04 取消分四层（契约 §6.3）：本接口 → 进程内 `threading.Event` → 生成循环逐 token 检查
→ 终态落库。跨实例取消仍是已知限制（`02-SSE事件协议与取消.md` 登记）。
"""

from uuid import UUID

from fastapi import APIRouter, Depends
from psycopg import Connection

from app import errors
from app.auth.identity import Principal, get_principal
from app.db import get_db
from app.repositories import chat as chat_repo
from app.services import chat as chat_service

router = APIRouter(prefix="/agent-runs", tags=["agent-runs"])

_TERMINAL = frozenset({"completed", "abstained", "cancelled", "timed_out", "failed"})


@router.get("/{run_id}", summary="查询运行状态")
async def get_run(
    run_id: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    run = chat_repo.get_run(conn, str(run_id))
    if run is None or run["user_id"] != principal.user_id:
        raise errors.not_found("运行不存在")
    return run


@router.post("/{run_id}/cancel", summary="取消运行（尽力而为）")
async def cancel_run(
    run_id: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    run = chat_repo.get_run(conn, str(run_id))
    if run is None or run["user_id"] != principal.user_id:
        raise errors.not_found("运行不存在")
    if run["status"] in _TERMINAL:
        raise errors.conflict("运行已结束，不能取消")

    # 先打进程内标志（生成循环逐 token 检查），再落库终态
    chat_service.request_cancel(str(run_id))
    return chat_repo.update_run(conn, str(run_id), "cancelled", error_code="CANCELLED")
