"""Celery 应用与入库任务（Day04 契约 C5）。

启动 worker（Windows 必须 --pool=solo，默认的 prefork 池依赖 fork）：
    uv run celery -A app.ingestion worker --pool=solo --loglevel=info

三条设计，和讲义参考仓库一致：
- `task_acks_late=True`：执行成功才确认，worker 崩溃后任务会被重投；
- `task_ignore_result=True`：不用 result backend，状态全部写 `ingestion_jobs`；
- 确定性 task_id：`ingest-{document_id}-{document_version_id}`，日志与重投能对上。

一条和参考仓库不同：
- 本仓库没有 embedding，任务体只是解析 + 切片 + 写片段（毫秒级本地计算），
  所以 worker 调用的是现成的 `_index_new_version`，不另写一套。

配置都在**调用时**读环境变量，不在 import 时固化成常量——否则测试里
`monkeypatch.setenv` 不生效。变量名不加前缀，与 `DATABASE_URL` 等现有变量一致。
"""

from __future__ import annotations

import os

from celery import Celery
from psycopg import OperationalError

import app.config  # noqa: F401  # 导入即加载 .env
from app.services import ingestion_service

DEFAULT_REDIS_URL = "redis://127.0.0.1:6379/0"

TASK_NAME = "pyknora.ingest_document"

celery_app = Celery("pyknora", broker=DEFAULT_REDIS_URL)
celery_app.conf.update(
    task_acks_late=True,
    task_ignore_result=True,
    broker_connection_retry_on_startup=True,
    worker_prefetch_multiplier=1,
)


def redis_url() -> str:
    return (os.environ.get("REDIS_URL") or "").strip() or DEFAULT_REDIS_URL


def eager_mode() -> bool:
    """`CELERY_TASK_ALWAYS_EAGER=1` 时任务在投递处同步执行，不需要 Redis 和 worker。

    测试与降级都靠它。每次调用时读，方便测试切换。
    """
    raw = (os.environ.get("CELERY_TASK_ALWAYS_EAGER") or "").strip().lower()
    return raw in ("1", "true", "yes", "on")


@celery_app.task(
    bind=True,
    name=TASK_NAME,
    max_retries=ingestion_service.MAX_RETRIES,
    retry_backoff=True,
    acks_late=True,
)
def ingest_document(
    self, workspace_id: str, document_id: str, document_version_id: str
) -> str:
    """入库一个版本。返回 "ready" / "reused" / "failed"。

    参数只传 UUID 字符串：任务消息必须能 JSON 序列化，连接、文件句柄都传不了。

    只对 `psycopg.OperationalError` 重试——数据库瞬时不可用，再跑一次可能成功；
    解析失败、格式不支持是确定性的，重试没有意义，直接 failed。
    """
    try:
        return ingestion_service.run_ingestion(
            workspace_id=workspace_id,
            document_id=document_id,
            document_version_id=document_version_id,
        )
    except OperationalError as exc:
        # 数据库瞬时不可用：退避重试；耗尽才置 failed
        if self.request.retries >= ingestion_service.MAX_RETRIES:
            ingestion_service.mark_failed_best_effort(
                document_version_id,
                error_code="database_unavailable",
                error_message=str(exc)[:500],
            )
            return "failed"
        raise self.retry(exc=exc) from exc
    except Exception as exc:  # noqa: BLE001 - 兜底：任务不能把异常抛回 Celery 而不留状态
        ingestion_service.mark_failed_best_effort(
            document_version_id,
            error_code=ingestion_service.error_code_for(exc),
            error_message=str(exc)[:500] or exc.__class__.__name__,
        )
        return "failed"


def enqueue_ingestion(
    *, workspace_id: str, document_id: str, document_version_id: str
) -> str:
    """投递任务，返回 task_id。broker 不可用时抛异常，由调用方转成 503。

    eager 模式下 `apply_async` 不碰 broker，直接在当前进程同步执行；
    这也是 16:00 降级方案的实现：不改代码，只换一个环境变量启动 API。
    """
    # 每次投递前同步配置：eager 与 broker 都是运行时可切换的
    celery_app.conf.task_always_eager = eager_mode()
    celery_app.conf.broker_url = redis_url()

    task_id = f"ingest-{document_id}-{document_version_id}"
    result = ingest_document.apply_async(
        kwargs={
            "workspace_id": workspace_id,
            "document_id": document_id,
            "document_version_id": document_version_id,
        },
        task_id=task_id,
    )
    return result.id
