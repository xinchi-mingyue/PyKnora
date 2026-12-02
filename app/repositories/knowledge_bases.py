"""知识库数据访问（成员二）。

只写 SQL，不判权限——权限由路由里的 `require()` 前置完成。
UUID 统一在 SQL 里 `::text` 成字符串，回到 dataclass 时不用再转换。
"""

from psycopg import Connection
from psycopg.rows import class_row

from app.models.entities import KnowledgeBase

_COLUMNS = """
    id::text                AS id,
    workspace_id::text      AS workspace_id,
    name,
    description,
    active_generation_id::text AS active_generation_id,
    deleted_at,
    created_at
"""


def create_kb(
    conn: Connection, workspace_id: str, name: str, description: str = ""
) -> KnowledgeBase:
    with conn.cursor(row_factory=class_row(KnowledgeBase)) as cur:
        cur.execute(
            f"""
            INSERT INTO knowledge_bases (workspace_id, name, description)
            VALUES (%s::uuid, %s, %s)
            RETURNING {_COLUMNS}
            """,
            (workspace_id, name, description),
        )
        return cur.fetchone()


def get_kb(
    conn: Connection, kb_id: str, *, include_deleted: bool = False
) -> KnowledgeBase | None:
    sql = f"SELECT {_COLUMNS} FROM knowledge_bases WHERE id = %s::uuid"
    if not include_deleted:
        sql += " AND deleted_at IS NULL"
    with conn.cursor(row_factory=class_row(KnowledgeBase)) as cur:
        cur.execute(sql, (kb_id,))
        return cur.fetchone()


def list_kbs(conn: Connection, workspace_id: str) -> list[KnowledgeBase]:
    """只返回该工作区未删除的库；工作区隔离靠这个 WHERE，不靠前端。"""
    with conn.cursor(row_factory=class_row(KnowledgeBase)) as cur:
        cur.execute(
            f"""
            SELECT {_COLUMNS}
            FROM knowledge_bases
            WHERE workspace_id = %s::uuid AND deleted_at IS NULL
            ORDER BY created_at DESC
            """,
            (workspace_id,),
        )
        return cur.fetchall()


def update_kb(
    conn: Connection, kb_id: str, name: str | None, description: str | None
) -> KnowledgeBase | None:
    """只更新传了的字段；None 表示保持原值。"""
    with conn.cursor(row_factory=class_row(KnowledgeBase)) as cur:
        cur.execute(
            f"""
            UPDATE knowledge_bases
               SET name        = COALESCE(%s, name),
                   description = COALESCE(%s, description)
             WHERE id = %s::uuid AND deleted_at IS NULL
            RETURNING {_COLUMNS}
            """,
            (name, description, kb_id),
        )
        return cur.fetchone()


def soft_delete_kb(conn: Connection, kb_id: str) -> None:
    conn.execute(
        "UPDATE knowledge_bases SET deleted_at = now() WHERE id = %s::uuid AND deleted_at IS NULL",
        (kb_id,),
    )


def list_document_ids(conn: Connection, kb_id: str) -> list[str]:
    """删除知识库时用它拿到要按 B4 清理的文档 ID。"""
    rows = conn.execute(
        "SELECT id::text FROM documents WHERE kb_id = %s::uuid AND deleted_at IS NULL",
        (kb_id,),
    ).fetchall()
    return [row[0] for row in rows]
