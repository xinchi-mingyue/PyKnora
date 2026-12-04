"""来源与文档版本的数据访问（成员二）。

删除顺序（契约 §2 B4）：解 current_version_id → 删 chunks → 删 versions → 删 documents。
调用方负责事务：get_db 在请求结束时统一提交/回滚。
"""

from psycopg import Connection
from psycopg.rows import class_row, dict_row

from app.models.entities import Document, DocumentVersion, Source
from app.repositories import indexing as indexing_repo
from app.repositories import jobs as jobs_repo

_SOURCE_COLUMNS = """
    id::text                AS id,
    workspace_id::text      AS workspace_id,
    source_type,
    source_locator,
    imported_at,
    source_title,
    permission_note,
    imported_by::text       AS imported_by,
    original_filename,
    mime_type
"""

_DOCUMENT_COLUMNS = """
    id::text                  AS id,
    workspace_id::text        AS workspace_id,
    kb_id::text               AS kb_id,
    logical_name,
    current_version_id::text  AS current_version_id,
    deleted_at,
    created_at
"""

_VERSION_COLUMNS = """
    id::text            AS id,
    document_id::text   AS document_id,
    source_id::text     AS source_id,
    content_sha256,
    version_no,
    parse_status,
    failure_reason,
    created_at
"""


def create_source(
    conn: Connection,
    workspace_id: str,
    source_locator: str,
    original_filename: str,
    mime_type: str,
    imported_by: str | None,
    source_title: str | None = None,
) -> Source:
    with conn.cursor(row_factory=class_row(Source)) as cur:
        cur.execute(
            f"""
            INSERT INTO sources
                (workspace_id, source_type, source_locator, source_title,
                 imported_by, original_filename, mime_type)
            VALUES (%s::uuid, 'upload', %s, %s, %s::uuid, %s, %s)
            RETURNING {_SOURCE_COLUMNS}
            """,
            (
                workspace_id,
                source_locator,
                source_title,
                imported_by,
                original_filename,
                mime_type,
            ),
        )
        return cur.fetchone()


def create_document(
    conn: Connection,
    document_id: str,
    workspace_id: str,
    kb_id: str,
    logical_name: str,
) -> Document:
    """document_id 由 2A 生成（契约 B1），不是数据库默认值。"""
    with conn.cursor(row_factory=class_row(Document)) as cur:
        cur.execute(
            f"""
            INSERT INTO documents (id, workspace_id, kb_id, logical_name)
            VALUES (%s::uuid, %s::uuid, %s::uuid, %s)
            RETURNING {_DOCUMENT_COLUMNS}
            """,
            (document_id, workspace_id, kb_id, logical_name),
        )
        return cur.fetchone()


def create_version(
    conn: Connection,
    version_id: str,
    document_id: str,
    source_id: str,
    content_sha256: str,
    parse_status: str = "pending",
) -> DocumentVersion:
    """version_no 取当前最大值 +1；并发冲突由 UNIQUE (document_id, version_no) 兜底。"""
    with conn.cursor(row_factory=class_row(DocumentVersion)) as cur:
        cur.execute(
            f"""
            INSERT INTO document_versions
                (id, document_id, source_id, content_sha256, version_no, parse_status)
            SELECT %s::uuid, %s::uuid, %s::uuid, %s, COALESCE(MAX(version_no), 0) + 1, %s
              FROM document_versions
             WHERE document_id = %s::uuid
            RETURNING {_VERSION_COLUMNS}
            """,
            (
                version_id,
                document_id,
                source_id,
                content_sha256,
                parse_status,
                document_id,
            ),
        )
        return cur.fetchone()


def get_document(
    conn: Connection, document_id: str, *, include_deleted: bool = False
) -> Document | None:
    sql = f"SELECT {_DOCUMENT_COLUMNS} FROM documents WHERE id = %s::uuid"
    if not include_deleted:
        sql += " AND deleted_at IS NULL"
    with conn.cursor(row_factory=class_row(Document)) as cur:
        cur.execute(sql, (document_id,))
        return cur.fetchone()


def list_documents(conn: Connection, kb_id: str) -> list[dict]:
    """文档列表 + 最新版本状态；不返回正文（契约 D3 的列表口径）。"""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT d.id::text          AS document_id,
                   d.logical_name,
                   v.version_no        AS latest_version,
                   v.parse_status      AS latest_status,
                   v.failure_reason    AS latest_failure_reason,
                   d.created_at
              FROM documents d
              LEFT JOIN LATERAL (
                   SELECT version_no, parse_status, failure_reason
                     FROM document_versions
                    WHERE document_id = d.id
                    ORDER BY version_no DESC
                    LIMIT 1
              ) v ON TRUE
             WHERE d.kb_id = %s::uuid AND d.deleted_at IS NULL
             ORDER BY d.created_at DESC
            """,
            (kb_id,),
        )
        return cur.fetchall()


def get_version_bundle(conn: Connection, version_id: str) -> dict | None:
    """交接①的读取入口：版本 + 来源 + 文档一次查齐，供 2B 切分时使用。

    2B 不该自己拼 sources / documents 的查询，也不该直接读 storage 路径——
    路径校验和正文读取都由 2A 提供（services.document_versions.read_original）。
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT v.id::text            AS version_id,
                   v.document_id::text   AS document_id,
                   v.version_no,
                   v.content_sha256,
                   v.parse_status,
                   s.id::text            AS source_id,
                   s.source_locator,
                   s.original_filename,
                   s.mime_type,
                   d.workspace_id::text  AS workspace_id,
                   d.logical_name,
                   d.deleted_at
              FROM document_versions v
              JOIN sources s   ON s.id = v.source_id
              JOIN documents d ON d.id = v.document_id
             WHERE v.id = %s::uuid
            """,
            (version_id,),
        )
        return cur.fetchone()


def list_versions(conn: Connection, document_id: str) -> list[DocumentVersion]:
    with conn.cursor(row_factory=class_row(DocumentVersion)) as cur:
        cur.execute(
            f"""
            SELECT {_VERSION_COLUMNS}
              FROM document_versions
             WHERE document_id = %s::uuid
             ORDER BY version_no DESC
            """,
            (document_id,),
        )
        return cur.fetchall()


def set_current_version(conn: Connection, document_id: str, version_id: str) -> None:
    conn.execute(
        "UPDATE documents SET current_version_id = %s::uuid WHERE id = %s::uuid",
        (version_id, document_id),
    )


def update_parse_status(
    conn: Connection,
    version_id: str,
    status: str,
    failure_reason: str | None = None,
) -> DocumentVersion | None:
    """2B 回传 {version_id, status, chunk_count, error} 后由 2A 落库（契约 B1）。

    状态与原因必须同一条 UPDATE 写：否则失败时状态改了、原因没写，
    或者重试成功后旧的 failure_reason 还留着，都会让“为什么失败”不可解释。
    """
    with conn.cursor(row_factory=class_row(DocumentVersion)) as cur:
        cur.execute(
            f"""
            UPDATE document_versions
               SET parse_status = %s,
                   failure_reason = %s
             WHERE id = %s::uuid
            RETURNING {_VERSION_COLUMNS}
            """,
            (status, failure_reason, version_id),
        )
        return cur.fetchone()


def get_version(conn: Connection, version_id: str) -> DocumentVersion | None:
    with conn.cursor(row_factory=class_row(DocumentVersion)) as cur:
        cur.execute(
            f"SELECT {_VERSION_COLUMNS} FROM document_versions WHERE id = %s::uuid",
            (version_id,),
        )
        return cur.fetchone()


def get_version_by_sha(
    conn: Connection, document_id: str, content_sha256: str
) -> DocumentVersion | None:
    """同一文档内按内容摘要查重（契约 B3：命中就不建新版本）。"""
    with conn.cursor(row_factory=class_row(DocumentVersion)) as cur:
        cur.execute(
            f"""
            SELECT {_VERSION_COLUMNS}
              FROM document_versions
             WHERE document_id = %s::uuid AND content_sha256 = %s
            """,
            (document_id, content_sha256),
        )
        return cur.fetchone()


def delete_document_cascade(conn: Connection, document_id: str) -> None:
    """契约 B4 的 ①②③④，四步在同一事务里（Day04 在②③之间多一步删入库任务）。

    ①②③ 即便只做逻辑删除也必须执行——否则索引里还留着正文，
    表现就是“删了还能搜到”（AUTH-10 专测）。
    """
    # ① 解开 documents → document_versions 的指针，否则第③步会被外键挡住
    conn.execute(
        "UPDATE documents SET current_version_id = NULL WHERE id = %s::uuid",
        (document_id,),
    )
    # ② 删片段（SQL 由成员三维护，见 repositories/indexing.py）
    indexing_repo.delete_chunks_by_document(conn, document_id)
    # ②' 删入库任务记录（Day04）：它外键指向版本，必须排在③之前
    jobs_repo.delete_jobs_by_document(conn, document_id)
    # ③ 删版本
    conn.execute(
        "DELETE FROM document_versions WHERE document_id = %s::uuid", (document_id,)
    )
    # ④ 逻辑删文档；硬删要另改，且需过契约缺口 G3 的签字
    conn.execute(
        "UPDATE documents SET deleted_at = now() WHERE id = %s::uuid", (document_id,)
    )


def list_current_version_ids(conn, kb_id: str) -> list[str]:
    """取该知识库下"未删除、且有当前版本"的版本 ID（建新代次时用）。"""
    rows = conn.execute(
        """
        SELECT current_version_id::text
          FROM documents
         WHERE kb_id = %s::uuid
           AND deleted_at IS NULL
           AND current_version_id IS NOT NULL
         ORDER BY created_at
        """,
        (kb_id,),
    ).fetchall()
    return [row[0] for row in rows]


def get_document_detail(conn: Connection, document_id: str) -> dict | None:
    """单文档详情（Day04 补 G5）：字段与列表一致，另带 kb_id 与当前版本指针。

    `latest_status` 仍是内部值（含 processing），由服务层折成对外三态。
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT d.id::text          AS document_id,
                   d.logical_name,
                   d.kb_id::text       AS kb_id,
                   d.workspace_id::text AS workspace_id,
                   d.current_version_id::text AS current_version_id,
                   v.version_no        AS latest_version,
                   v.parse_status      AS latest_status,
                   v.failure_reason    AS latest_failure_reason,
                   d.created_at
              FROM documents d
              LEFT JOIN LATERAL (
                   SELECT version_no, parse_status, failure_reason
                     FROM document_versions
                    WHERE document_id = d.id
                    ORDER BY version_no DESC
                    LIMIT 1
              ) v ON TRUE
             WHERE d.id = %s::uuid AND d.deleted_at IS NULL
            """,
            (document_id,),
        )
        return cur.fetchone()
