"""Day04 入库任务接口（契约 D1 #3、#4）。

两条：
    GET  /jobs/{job_id}          轮询入库状态（document:read）
    POST /jobs/{job_id}/retry    失败/卡死任务重投（document:write）

授权口径沿用 Day02 契约 A2 与 `require_in()` 的既有分档：
    读：不是该工作区成员 → 404（与"不存在"同码，不泄露存在性）
    写：不是成员、或角色不够 → 403
`job_id` 直接拿 URL 里的 UUID 去查，查不到一律 404，不回显任何归属信息。
"""

from uuid import UUID

from fastapi import APIRouter, Depends
from psycopg import Connection

from app import errors
from app.auth.identity import Principal, get_principal
from app.auth.policy import require_in
from app.db import get_db
from app.repositories import jobs as jobs_repo
from app.services import ingestion_service

router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.get("/{job_id}", summary="查询入库任务状态")
async def get_job(
    job_id: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    job = jobs_repo.get_job(conn, str(job_id))
    if job is None:
        raise errors.not_found("任务不存在")
    # 读操作：非成员 → 404，授权通过后什么都不用做
    await require_in(conn, principal, job["workspace_id"], "document:read")
    return job


@router.post("/{job_id}/retry", summary="重投失败或卡死的入库任务")
async def retry_job(
    job_id: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    job = jobs_repo.get_job(conn, str(job_id))
    if job is None:
        raise errors.not_found("任务不存在")
    # 写操作：非成员 / 角色不够 → 403（SEC-02）
    await require_in(conn, principal, job["workspace_id"], "document:write")
    return ingestion_service.retry_job(conn, job)
