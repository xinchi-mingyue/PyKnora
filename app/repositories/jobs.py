"""Day04 异步入库任务（`ingestion_jobs`）的数据访问。

只写 SQL，不判权限——权限在路由层用 `require_in()`。
UUID 统一 `::text` 读出，Python 层全程用字符串（与 Day02/Day03 一致）。

状态机只有四个值：queued / running / ready / failed（迁移 005 的 CHECK 约束）。
`updated_at` 由这里每个写操作显式 `now()`，卡死判定靠它，不依赖触发器。
"""

from psycopg import Connection
from psycopg.rows import dict_row

# 对外字段名和契约 C4 的响应体逐字对齐（job_id 而非 id）
_COLUMNS = """
    id::text                  AS job_id,
    workspace_id::text        AS workspace_id,
    document_id::text         AS document_id,
    document_version_id::text AS document_version_id,
    status,
    attempt_count,
    error_code,
    error_message,
    created_at,
    updated_at
"""


def create_or_reset_job(
    conn: Connection,
    *,
    workspace_id: str,
    document_id: str,
    document_version_id: str,
) -> dict:
    """登记一次入库任务；同一版本重复登记只累加 `attempt_count`。

    为什么用 ON CONFLICT 而不是先查后插：
        唯一键 `(document_id, document_version_id)` 是幂等的第一道防线，
        用一次原子 upsert 表达，避免"查不到 → 并发插入 → 唯一键冲突"的竞态。

    为什么冲突时要把状态重置为 queued、清空 error：
        重复登记意味着"这个版本要重新处理一次"，上一轮的失败原因不该带过来。
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            INSERT INTO ingestion_jobs
                   (workspace_id, document_id, document_version_id, status)
            VALUES (%s, %s, %s, 'queued')
            ON CONFLICT (document_id, document_version_id) DO UPDATE
               SET status        = 'queued',
                   attempt_count = ingestion_jobs.attempt_count + 1,
                   error_code    = NULL,
                   error_message = NULL,
                   updated_at    = now()
            RETURNING {_COLUMNS}
            """,
            (workspace_id, document_id, document_version_id),
        )
        return cur.fetchone()


def get_job(conn: Connection, job_id: str) -> dict | None:
    """按 job_id 取任务；不存在返回 None（路由层据此返回 404）。"""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM ingestion_jobs WHERE id::text = %s", (job_id,)
        )
        return cur.fetchone()


def get_job_by_version(
    conn: Connection, document_id: str, document_version_id: str
) -> dict | None:
    """按 (文档, 版本) 取任务；worker 幂等复查与 G4 联动用。"""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT {_COLUMNS} FROM ingestion_jobs
             WHERE document_id = %s::uuid AND document_version_id = %s::uuid
            """,
            (document_id, document_version_id),
        )
        return cur.fetchone()


def mark_job(
    conn: Connection,
    job_id: str,
    status: str,
    *,
    error_code: str | None = None,
    error_message: str | None = None,
) -> dict:
    """改状态并刷新 `updated_at`；终态时把错误原因一起写掉。

    `status` 的合法值由迁移 005 的 CHECK 约束兜底，这里不再重复校验——
    校验放两份，改一处漏一处比报错更难查。
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            UPDATE ingestion_jobs
               SET status        = %s,
                   error_code    = %s,
                   error_message = %s,
                   updated_at    = now()
             WHERE id::text = %s
            RETURNING {_COLUMNS}
            """,
            (status, error_code, error_message, job_id),
        )
        return cur.fetchone()


def reset_for_retry(conn: Connection, job_id: str) -> dict:
    """人工重投：状态回 queued、`attempt_count` 加一、清空上一轮的错误原因。"""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            UPDATE ingestion_jobs
               SET status        = 'queued',
                   attempt_count = attempt_count + 1,
                   error_code    = NULL,
                   error_message = NULL,
                   updated_at    = now()
             WHERE id::text = %s
            RETURNING {_COLUMNS}
            """,
            (job_id,),
        )
        return cur.fetchone()


def get_job_by_version_id(conn: Connection, document_version_id: str) -> dict | None:
    """只按版本找任务。worker 的兜底路径手里只有 version_id，没有 document_id。"""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT {_COLUMNS} FROM ingestion_jobs "
            "WHERE document_version_id::text = %s",
            (document_version_id,),
        )
        return cur.fetchone()


def lock_document(conn: Connection, document_id: str) -> dict | None:
    """锁住文档行并返回它所在的库；文档不存在或已删除返回 None。

    `FOR UPDATE` 让同一个文档的两个并发任务串行执行，幂等检查才可靠。
    必须在事务里调用，否则锁刚拿到就释放了。
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id::text AS document_id, kb_id::text AS kb_id
              FROM documents
             WHERE id = %s::uuid AND deleted_at IS NULL
               FOR UPDATE
            """,
            (document_id,),
        )
        return cur.fetchone()


def delete_jobs_by_document(conn: Connection, document_id: str) -> int:
    """B4 删除流程的一步：文档要删了，它的入库任务记录一起删，返回删除行数。

    必须排在"删版本"之前——`ingestion_jobs.document_version_id` 有外键指向版本，
    先删版本会被外键挡住。
    """
    cur = conn.execute(
        "DELETE FROM ingestion_jobs WHERE document_id = %s::uuid", (document_id,)
    )
    return cur.rowcount
