"""Day04 异步入库任务的重投入口（契约 C4 / C5）。

本文件目前只有"人工重投"这一条业务逻辑；任务本体（`ingest_document`）与
Celery 应用在 `app/ingestion.py`，等 M5-2 落地后这里会复用同一个投递函数。

为什么要单独放在 service 而不是直接写进路由：
    重投的判定（可不可投、卡死多久算卡死、投递失败怎么办）是业务规则，
    路由只该做参数校验与鉴权。规则写在这里，`tests/test_jobs_api.py` 能直接测，
    将来 worker 与 beat 清扫（方案 C）也复用同一份判定。

提交点（契约 C3，最容易埋雷）：
    `get_db()` 是在**请求结束后**才 commit 的。投递必须在行数据已提交之后发生，
    否则 worker 可能读不到还没提交的 job 行。所以重投流程是：
    改行 → 显式 commit → 投递。投递失败再把行改成 failed 并返回 503。
"""

from datetime import UTC, datetime, timedelta

from psycopg import Connection

from app import errors
from app.repositories import jobs as jobs_repo

# 卡死判定：queued/running 且超过这个时间没更新，视为消息已丢，允许人工重投（方案 B）
STUCK_JOB_TIMEOUT = timedelta(minutes=10)

_ACTIVE_STATUSES = ("queued", "running")


def _is_stuck(job: dict) -> bool:
    if job["status"] not in _ACTIVE_STATUSES:
        return False
    return datetime.now(UTC) - job["updated_at"] > STUCK_JOB_TIMEOUT


def is_retryable(job: dict) -> bool:
    """只有 failed 或"卡死"的任务才重投；活跃任务与已完成的幂等返回。"""
    return job["status"] == "failed" or _is_stuck(job)


def _enqueue(job: dict) -> None:
    """投递任务。延迟导入：M5-2 的 `app/ingestion.py` 尚未落地时，
    这里抛的是 ImportError，由 `retry_job` 统一转成 503，而不是让整个 API 起不来。
    """
    from app.ingestion import enqueue_ingestion

    enqueue_ingestion(
        workspace_id=job["workspace_id"],
        document_id=job["document_id"],
        document_version_id=job["document_version_id"],
    )


def retry_job(conn: Connection, job: dict) -> dict:
    """人工重投。返回最新任务状态。

    - 不可重投（活跃未超时、已 ready）→ **幂等返回当前状态**，不报错（契约 C4）。
      这条是讲义方案 B 的口径：重复点重试不该给用户一个错误。
    - 可重投 → 状态回 queued、`attempt_count+1` → commit → 投递。
    - 投递失败（broker 不可用）→ 行置 failed（`dependency_unavailable`）→ 503。
    """
    if not is_retryable(job):
        return job

    updated = jobs_repo.reset_for_retry(conn, job["job_id"])
    conn.commit()  # 契约 C3：先提交，再投递

    try:
        _enqueue(updated)
    except Exception as exc:  # 队列不可用的原因很多，统一转 503
        jobs_repo.mark_job(
            conn,
            job["job_id"],
            "failed",
            error_code="dependency_unavailable",
            error_message="任务队列不可用，稍后可重试",
        )
        conn.commit()
        raise errors.api_error(
            503, "dependency_unavailable", "任务队列不可用，稍后重试"
        ) from exc
    return updated
