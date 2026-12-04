"""Day04 异步入库的业务逻辑（契约 C3 / C4 / C5）。

三块：
- `register_and_enqueue`  上传路径用：登记 job → 显式 commit → 投递
- `run_ingestion`         worker 用：锁行 → 幂等检查 → 调现成的 `_index_new_version`
- `retry_job`             `POST /jobs/{id}/retry` 用：失败或卡死才重投

提交点（契约 C3，最容易埋雷）：
    `get_db()` 是在**请求结束后**才 commit 的。投递必须在行数据已提交之后发生，
    否则 worker 可能读不到还没提交的版本行。所以上传与重投都是：改行 → 显式 commit → 投递。
    投递失败再把行改成 failed 并返回 503。

任务体为什么直接调 `_index_new_version`（Day02 的私有函数）：
    它是本仓库唯一的建索引入口，导入、加新版本、G4 重试三处都在调。
    worker 调同一个函数，不另写一套，避免"两条路径建出来的索引不一样"。
    它把解析、切片、写片段写在一个事务里——本仓库没有 embedding 这类外部慢调用，
    解析是毫秒级的本地计算，所以不按讲义拆"事务外慢活"。
"""

from __future__ import annotations

import logging
import os
from datetime import UTC, datetime, timedelta

import psycopg
from psycopg import Connection
from starlette.exceptions import HTTPException

from app import errors
from app.repositories import documents as document_repo
from app.repositories import jobs as jobs_repo
from app.repositories import knowledge_bases as kb_repo
from app.services import document_versions
from app.services.parsing import EmptyDocument, ParseError, UnsupportedFormat

# 卡死判定：queued/running 且超过这个时间没更新，视为消息已丢，允许人工重投（方案 B）
STUCK_JOB_TIMEOUT = timedelta(minutes=10)

# 数据库瞬时不可用时的最大重试次数（指数退避由 Celery 的 retry_backoff 负责）
MAX_RETRIES = 3

_ACTIVE_STATUSES = ("queued", "running")

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------- 投递


def _enqueue(job: dict) -> None:
    """投递任务。延迟导入 `app.ingestion`：Celery 只在真正投递时才被加载。"""
    from app.ingestion import enqueue_ingestion

    enqueue_ingestion(
        workspace_id=job["workspace_id"],
        document_id=job["document_id"],
        document_version_id=job["document_version_id"],
    )


def _mark_unavailable(conn: Connection, job: dict) -> None:
    """broker 不可用：job 与版本都置 failed，原因可见，不假装成功。"""
    jobs_repo.mark_job(
        conn,
        job["job_id"],
        "failed",
        error_code="dependency_unavailable",
        error_message="任务队列不可用，稍后可重试",
    )
    try:
        document_versions.mark_version_status(
            conn, job["document_version_id"], "failed", "任务队列不可用，请稍后重试"
        )
    except HTTPException:
        # 版本已不在可转 failed 的状态——job 的状态以版本为准
        pass
    conn.commit()


def register_and_enqueue(
    conn: Connection,
    *,
    workspace_id: str,
    document_id: str,
    document_version_id: str,
) -> dict:
    """上传路径的出口：登记 job → commit → 投递，返回任务的最新状态。

    eager 模式下投递即同步执行完，返回时 job 已是 ready / failed；
    正常模式下返回时 job 是 queued，由 worker 处理。
    """
    job = jobs_repo.create_or_reset_job(
        conn,
        workspace_id=workspace_id,
        document_id=document_id,
        document_version_id=document_version_id,
    )
    conn.commit()  # 契约 C3：先提交，再投递

    try:
        _enqueue(job)
    except Exception as exc:  # 队列不可用的原因很多，统一转 503
        _mark_unavailable(conn, job)
        raise errors.api_error(
            503, "dependency_unavailable", "任务队列不可用，稍后重试"
        ) from exc

    return jobs_repo.get_job(conn, job["job_id"]) or job


def _is_stuck(job: dict) -> bool:
    if job["status"] not in _ACTIVE_STATUSES:
        return False
    return datetime.now(UTC) - job["updated_at"] > STUCK_JOB_TIMEOUT


def is_retryable(job: dict) -> bool:
    """只有 failed 或"卡死"的任务才重投；活跃任务与已完成的幂等返回。"""
    return job["status"] == "failed" or _is_stuck(job)


def retry_job(conn: Connection, job: dict) -> dict:
    """人工重投。返回最新任务状态。

    - 不可重投（活跃未超时、已 ready）→ **幂等返回当前状态**，不报错（契约 C4）。
      重复点重试不该给用户一个错误。
    - 可重投 → 状态回 queued、`attempt_count+1` → commit → 投递。
    - 投递失败（broker 不可用）→ 行置 failed → 503。
    """
    if not is_retryable(job):
        return job

    updated = jobs_repo.reset_for_retry(conn, job["job_id"])
    conn.commit()  # 契约 C3：先提交，再投递

    try:
        _enqueue(updated)
    except Exception as exc:  # 队列不可用的原因很多，统一转 503
        _mark_unavailable(conn, updated)
        raise errors.api_error(
            503, "dependency_unavailable", "任务队列不可用，稍后重试"
        ) from exc
    return jobs_repo.get_job(conn, job["job_id"]) or updated


# ---------------------------------------------------------------- 错误码


def error_code_for(exc: BaseException) -> str:
    """把异常映射成 `ingestion_jobs.error_code`。"""
    if isinstance(exc, UnsupportedFormat):
        return "unsupported_format"
    if isinstance(exc, EmptyDocument):
        return "empty_content"
    if isinstance(exc, ParseError):
        return "corrupted_file"
    if isinstance(exc, HTTPException):
        return "invalid_document"
    return "indexing_failed"


def _message_for(exc: BaseException) -> str:
    if isinstance(exc, HTTPException):
        detail = exc.detail
        if isinstance(detail, dict):
            return str(detail.get("message") or detail)
        return str(detail)
    return str(exc)[:500] or exc.__class__.__name__


# ---------------------------------------------------------------- 任务体


def _connect() -> psycopg.Connection:
    """worker 自己开连接，不复用请求的连接（任务在另一个进程里跑）。"""
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise RuntimeError("未设置环境变量 DATABASE_URL，worker 无法连接数据库")
    return psycopg.connect(dsn)


def _set_job_status(
    conn: Connection,
    document_version_id: str,
    status: str,
    error_code: str | None = None,
    error_message: str | None = None,
) -> None:
    """按版本找 job 并改状态；没有 job 行（Day04 之前建的版本）就什么都不做。"""
    job = jobs_repo.get_job_by_version_id(conn, document_version_id)
    if job is not None:
        jobs_repo.mark_job(
            conn,
            job["job_id"],
            status,
            error_code=error_code,
            error_message=error_message,
        )


def run_ingestion(
    *, workspace_id: str, document_id: str, document_version_id: str
) -> str:
    """入库一个版本，返回 "ready" / "reused" / "failed"。

    两段短事务：
    1. 锁文档行 → 幂等检查（版本已 ready 直接返回 reused）→ 取原文 → 标记进行中
    2. savepoint 包住建索引；失败则回滚 savepoint 后把版本与 job 置 failed

    `psycopg.OperationalError` 不在这里吞：数据库不通不是"文档处理失败"，
    要让 Celery 退避重试（见 `app/ingestion.py`）。
    """
    with _connect() as conn:
        # ---- 事务 1：锁行 + 幂等检查 ----
        with conn.transaction():
            doc = jobs_repo.lock_document(conn, document_id)
            if doc is None:
                document_versions.mark_version_status(
                    conn, document_version_id, "failed", "文档已删除，不再入库"
                )
                _set_job_status(
                    conn,
                    document_version_id,
                    "failed",
                    "document_deleted",
                    "文档已删除",
                )
                return "failed"

            version = document_repo.get_version(conn, document_version_id)
            if version is None:
                _set_job_status(
                    conn,
                    document_version_id,
                    "failed",
                    "version_missing",
                    "文档版本不存在",
                )
                return "failed"
            if version.parse_status == "ready":
                # 重复投递 / 崩溃重投：版本早就建好了，只把 job 对齐
                _set_job_status(conn, document_version_id, "ready")
                return "reused"

            original = document_versions.read_original(conn, document_version_id)
            _set_job_status(conn, document_version_id, "running")
            document_versions.mark_version_status(
                conn, document_version_id, "processing"
            )

        # ---- 事务 2：建索引（savepoint）----
        try:
            with conn.transaction():
                kb = kb_repo.get_kb(conn, doc["kb_id"])
                document_versions._index_new_version(
                    conn,
                    kb,
                    document_version_id,
                    original["filename"],
                    original["content"],
                )
                _set_job_status(conn, document_version_id, "ready")
        except psycopg.OperationalError:
            raise  # 瞬时故障，交给 Celery 重试
        except Exception as exc:  # noqa: BLE001 - 确定性失败：落状态，不往上抛
            code = error_code_for(exc)
            message = _message_for(exc)
            with conn.transaction():
                document_versions.mark_version_status(
                    conn, document_version_id, "failed", message
                )
                _set_job_status(conn, document_version_id, "failed", code, message)
            return "failed"

    return "ready"


def mark_failed_best_effort(
    document_version_id: str, *, error_code: str, error_message: str
) -> None:
    """任务层兜底：任务体自己没来得及落状态时，把版本与 job 标成 failed。

    best-effort：连不上库或状态不允许转移时静默放弃，不再抛出——
    这个函数已经在处理异常了，再抛只会盖掉原始错误。
    """
    try:
        with _connect() as conn, conn.transaction():
            _set_job_status(
                conn, document_version_id, "failed", error_code, error_message
            )
            try:
                document_versions.mark_version_status(
                    conn, document_version_id, "failed", error_message
                )
            except HTTPException:
                logger.warning(
                    "版本 %s 已不能转为 failed，跳过（job 已标记）", document_version_id
                )
    except Exception:
        logger.exception(
            "兜底落 failed 状态也失败了：version=%s code=%s",
            document_version_id,
            error_code,
        )
