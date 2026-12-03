"""代次管理的 HTTP 入口服务（契约 D1 扩展：构建 / 激活 / 回滚）。

只做三件事的编排，真正的状态机与校验在 `services/index_migration.py`：

- 构建：`start_generation` → 收集当前版本的原文 → `fill_generation`
- 激活：`validate_generation` → `activate_generation`
- 回滚：取最近一个 `retired` 代次 → `rollback_generation`

为什么构建时要读原文：
`document_versions` 没有正文列（02 文档 L1），新代次只能由调用方显式传入文本。
这里统一走 2A 的 `read_original()`，不自己拼 storage 路径。

为什么空库直接拒绝：
`validate_generation` 要求片段数 > 0；空库建出来的代次永远无法激活，
提前给一句清楚的 400，比让用户看到 "片段数必须大于 0" 更容易排查。
"""

from psycopg import Connection

from app import errors
from app.models.entities import KnowledgeBase
from app.repositories import documents as document_repo
from app.repositories import indexing as indexing_repo
from app.services import document_versions as document_service
from app.services import index_migration
from app.services.index_migration import GenerationStateError
from app.services.indexing import DEFAULT_CHUNK_CFG


def _state_error(exc: Exception) -> Exception:
    """把状态机异常翻译成 400，避免以 500 形式暴露内部实现。"""
    return errors.invalid_input(str(exc))


def build(conn: Connection, kb: KnowledgeBase) -> dict:
    """为知识库构建新代次（G2），返回代次信息与写入片段数。"""
    version_ids = document_repo.list_current_version_ids(conn, kb.id)
    if not version_ids:
        raise errors.invalid_input("这个知识库还没有可建索引的文档，先导入文档再建代次")

    fingerprint = index_migration.config_fingerprint(DEFAULT_CHUNK_CFG)
    try:
        generation_id = index_migration.start_generation(conn, kb.id, fingerprint)
        items = []
        for version_id in version_ids:
            bundle = document_service.read_original(conn, version_id)
            items.append((version_id, bundle["content"]))
        written = index_migration.fill_generation(
            conn, generation_id, items, cfg=DEFAULT_CHUNK_CFG
        )
    except (GenerationStateError, LookupError, ValueError) as exc:
        raise _state_error(exc) from exc

    generation = next(
        (
            g
            for g in indexing_repo.list_generations(conn, kb.id)
            if g["id"] == generation_id
        ),
        None,
    )
    return {
        "generation_id": generation_id,
        "generation_no": generation["generation_no"] if generation else None,
        "chunk_count": written,
        "status": "building",
    }


def activate(conn: Connection, kb: KnowledgeBase, generation_id: str) -> dict:
    """校验并激活指定代次。"""
    known = {g["id"] for g in indexing_repo.list_generations(conn, kb.id)}
    if generation_id not in known:
        raise errors.not_found("代次不存在")

    try:
        index_migration.validate_generation(conn, generation_id)
        index_migration.activate_generation(conn, kb.id, generation_id)
    except (GenerationStateError, LookupError, ValueError) as exc:
        raise _state_error(exc) from exc

    return {"generation_id": generation_id, "status": "active"}


def rollback(conn: Connection, kb: KnowledgeBase) -> dict:
    """回滚到最近一个被换下来的代次（retired → active）。"""
    generations = indexing_repo.list_generations(conn, kb.id)
    retired = [g for g in generations if g["status"] == "retired"]
    if not retired:
        raise errors.not_found("没有可回滚的代次（需要一代曾经上线、后来被换下来）")

    target = max(retired, key=lambda g: g["generation_no"])
    try:
        index_migration.rollback_generation(conn, kb.id, target["id"])
    except (GenerationStateError, LookupError, ValueError) as exc:
        raise _state_error(exc) from exc

    return {
        "generation_id": target["id"],
        "generation_no": target["generation_no"],
        "status": "active",
    }
