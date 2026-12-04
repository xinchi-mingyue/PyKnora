"""Day03 会话 / 消息 / 引用 / 运行的数据访问。

只写 SQL，不判权限——权限在路由层用 `require()`，归属校验在服务层。
UUID 统一 `::text` 读出，Python 层全程用字符串。
"""

from psycopg import Connection
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

_CONV_COLUMNS = """
    id::text           AS id,
    workspace_id::text AS workspace_id,
    user_id::text      AS user_id,
    title,
    kb_ids::text[]     AS kb_ids,
    created_at,
    closed_at
"""

_MSG_COLUMNS = """
    id::text              AS id,
    conversation_id::text AS conversation_id,
    role,
    content,
    status,
    run_id::text          AS run_id,
    created_at
"""

_RUN_COLUMNS = """
    id::text              AS id,
    conversation_id::text AS conversation_id,
    user_id::text         AS user_id,
    status,
    error_code,
    usage,
    started_at,
    finished_at
"""

_TERMINAL = ("completed", "abstained", "cancelled", "timed_out", "failed")


def create_conversation(
    conn: Connection,
    workspace_id: str,
    user_id: str,
    kb_ids: list[str],
    title: str = "",
) -> dict:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            INSERT INTO conversations (workspace_id, user_id, title, kb_ids)
            VALUES (%s::uuid, %s::uuid, %s, %s::uuid[])
            RETURNING {_CONV_COLUMNS}
            """,
            (workspace_id, user_id, title, kb_ids),
        )
        return cur.fetchone()


def get_conversation(conn: Connection, conversation_id: str) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT {_CONV_COLUMNS} FROM conversations WHERE id = %s::uuid",
            (conversation_id,),
        )
        return cur.fetchone()


def list_messages(
    conn: Connection, conversation_id: str, limit: int = 50
) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            SELECT {_MSG_COLUMNS}
              FROM messages
             WHERE conversation_id = %s::uuid
             ORDER BY created_at
             LIMIT %s
            """,
            (conversation_id, limit),
        )
        return cur.fetchall()


def create_message(
    conn: Connection,
    conversation_id: str,
    role: str,
    content: str,
    status: str,
    run_id: str | None = None,
) -> dict:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            INSERT INTO messages (conversation_id, role, content, status, run_id)
            VALUES (%s::uuid, %s, %s, %s, %s::uuid)
            RETURNING {_MSG_COLUMNS}
            """,
            (conversation_id, role, content, status, run_id),
        )
        return cur.fetchone()


def add_citations(conn: Connection, message_id: str, citations: list[dict]) -> None:
    if not citations:
        return
    with conn.cursor() as cur:
        cur.executemany(
            """
            INSERT INTO message_citations
                (message_id, chunk_id, document_version_id,
                 start_offset, end_offset, quote_hash)
            VALUES (%s::uuid, %s::uuid, %s::uuid, %s, %s, %s)
            """,
            [
                (
                    message_id,
                    c["chunk_id"],
                    c["document_version_id"],
                    c["start_offset"],
                    c["end_offset"],
                    c["quote_hash"],
                )
                for c in citations
            ],
        )


def get_citations(conn: Connection, message_id: str) -> list[dict]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id::text              AS citation_id,
                   chunk_id::text        AS chunk_id,
                   document_version_id::text AS document_version_id,
                   start_offset,
                   end_offset,
                   quote_hash
              FROM message_citations
             WHERE message_id = %s::uuid
             ORDER BY created_at
            """,
            (message_id,),
        )
        return cur.fetchall()


def find_deleted_versions(conn: Connection, version_ids: list[str]) -> set[str]:
    """一批版本 ID 里，哪些已经不存在了（= 所属文档已被删除）。

    判定依据（Day03 遗留补齐）：删除文档走 B4 四步，`document_versions` 的行会被真的删掉；
    而给文档追加新版本只是让旧版本不再是 `current_version_id`，旧行还在。
    所以"版本行不存在"恰好等价于"文档已删除"，不会把"更新了文档"误判成"删除了文档"。

    非法 UUID 直接当作已删除：引用指向一个不存在的版本，与指向已删除的版本对读者是一回事。
    """
    if not version_ids:
        return set()
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT v AS id
              FROM unnest(%s::text[]) AS v
             WHERE NOT EXISTS (
                   SELECT 1 FROM document_versions dv WHERE dv.id::text = v
             )
            """,
            (version_ids,),
        )
        return {row[0] for row in cur.fetchall()}


def get_latest_citation_by_chunk(conn: Connection, chunk_id: str) -> dict | None:
    """按 chunk 查最近一条落库引用（读取端点做 quote_hash 复核用）。

    同一片段可能被多条消息引用；它们应当指向同一版本、同一哈希，
    取最近一条即可。`message_citations` 不存正文，只存定位与哈希。
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT document_version_id::text AS document_version_id,
                   quote_hash
              FROM message_citations
             WHERE chunk_id = %s::uuid
             ORDER BY created_at DESC
             LIMIT 1
            """,
            (chunk_id,),
        )
        return cur.fetchone()


def create_run(conn: Connection, conversation_id: str, user_id: str) -> dict:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            INSERT INTO agent_runs (conversation_id, user_id, status)
            VALUES (%s::uuid, %s::uuid, 'running')
            RETURNING {_RUN_COLUMNS}
            """,
            (conversation_id, user_id),
        )
        return cur.fetchone()


def update_run(
    conn: Connection,
    run_id: str,
    status: str,
    error_code: str | None = None,
    usage: dict | None = None,
) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"""
            UPDATE agent_runs
               SET status      = %s,
                   error_code  = COALESCE(%s, error_code),
                   usage       = COALESCE(%s, usage),
                   finished_at = CASE WHEN %s = ANY(%s::text[]) THEN now() ELSE finished_at END
             WHERE id = %s::uuid
            RETURNING {_RUN_COLUMNS}
            """,
            (
                status,
                error_code,
                Jsonb(usage) if usage is not None else None,
                status,
                list(_TERMINAL),
                run_id,
            ),
        )
        return cur.fetchone()


def get_run(conn: Connection, run_id: str) -> dict | None:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            f"SELECT {_RUN_COLUMNS} FROM agent_runs WHERE id = %s::uuid",
            (run_id,),
        )
        return cur.fetchone()
