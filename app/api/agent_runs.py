"""Day03 运行记录接口：查询状态、取消。

本轮取消是进程内"尽力而为"：只把运行标记为 cancelled，
不会中断已经发出的模型请求；多实例下的跨进程取消属 Day4。
"""

from uuid import UUID

from fastapi import APIRouter, Depends
from psycopg import Connection

from app import errors
from app.auth.identity import Principal, get_principal
from app.db import get_db
from app.repositories import chat as chat_repo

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

    return chat_repo.update_run(conn, str(run_id), "cancelled", error_code="CANCELLED")
