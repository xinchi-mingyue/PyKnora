"""知识库服务（2A，成员二）。

契约 D1 #1–#4。路由只做参数与鉴权，业务规则在这里。
"""

from psycopg import Connection

from app import errors
from app.models.entities import KnowledgeBase
from app.repositories import documents as document_repo
from app.repositories import knowledge_bases as kb_repo

NAME_MIN_LEN = 1
NAME_MAX_LEN = 100


def _clean_name(name: str) -> str:
    cleaned = (name or "").strip()
    if not NAME_MIN_LEN <= len(cleaned) <= NAME_MAX_LEN:
        raise errors.invalid_input("知识库名称需为 1–100 个字符（trim 后）")
    return cleaned


def create(
    conn: Connection, workspace_id: str, name: str, description: str = ""
) -> KnowledgeBase:
    return kb_repo.create_kb(
        conn, workspace_id, _clean_name(name), (description or "").strip()
    )


def list_for_workspace(conn: Connection, workspace_id: str) -> list[KnowledgeBase]:
    return kb_repo.list_kbs(conn, workspace_id)


def get_in_workspace(conn: Connection, workspace_id: str, kb_id: str) -> KnowledgeBase:
    """资源归属检查：必须存在、未删除、且属于 URL 里的 wid，否则统一 404。

    只用 wid 过滤不够——A 区用户拿 B 区的 kid 拼 A 的 URL 时，
    必须在这里挡住（AUTH-04）。
    """
    kb = kb_repo.get_kb(conn, kb_id)
    if kb is None or kb.workspace_id != workspace_id:
        raise errors.not_found("知识库不存在")
    return kb


def update(
    conn: Connection, kb: KnowledgeBase, name: str | None, description: str | None
) -> KnowledgeBase:
    cleaned = _clean_name(name) if name is not None else None
    cleaned_description = description.strip() if description is not None else None
    updated = kb_repo.update_kb(conn, kb.id, cleaned, cleaned_description)
    if updated is None:
        raise errors.not_found("知识库不存在")
    return updated


def delete(conn: Connection, kb: KnowledgeBase) -> None:
    """契约 B4：先按四步清理其下每个文档，再把知识库逻辑删除。"""
    for document_id in kb_repo.list_document_ids(conn, kb.id):
        document_repo.delete_document_cascade(conn, document_id)
    kb_repo.soft_delete_kb(conn, kb.id)
