"""检索接口（契约 D1 第 8 条，成员四）。

安全顺序（讲义 7.4 / 数据流图 Q1~Q4）：
    可信身份 → 查库确定真实 workspace_id（不信 URL 里的 wid）
    → require() 判权 → 限定范围（active 代次 + 未删除文档的当前版本）
    → 检索 → 组装可引用证据

M3-1 起支持两种检索模式（只换排序与打分，不改鉴权/范围）：
    mode=keyword（默认）整句子串 ILIKE，score 恒为 null，行为与改造前一致
    mode=keyword_terms 关键词 OR 召回 + 命中词数/词数排序，不依赖 pg_trgm
    mode=trgm          pg_trgm 相似度排序，score 为 [0,1] 实数
M3-4 增加第三种，Day02 遗留 N4 增加第四种（字面 + 向量）：
    mode=fusion        低 df 关键词召回 + 融合打分（词命中率 0.6 + 相似度 0.4）
    mode=hybrid        fusion 同款字面分与向量余弦各取候选后加权合并（需 EMBEDDING_ENABLED=1）
越权判定在五种模式下走同一条路径，mode 不能绕过授权。
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from psycopg import Connection
from pydantic import BaseModel, Field

from app.auth.identity import Principal, get_principal
from app.auth.policy import require
from app.db import get_db
from app.repositories import indexing

router = APIRouter(
    prefix="/workspaces/{wid}/knowledge-bases/{kid}/search",
    tags=["search"],
)


class SearchRequest(BaseModel):
    query: str
    top_k: int = 10
    # 默认 keyword = 改造前的行为：不传 mode 的调用方完全不受影响
    mode: Literal["keyword", "keyword_terms", "trgm", "fusion", "hybrid"] = "keyword"
    # 对 trgm / fusion 生效；0.0 表示不过滤（两种分数都在 [0,1]，不会为负）
    min_score: float = Field(default=0.0, ge=0.0, le=1.0)


@router.post("")
async def search(
    wid: str,  # 仅用于路由匹配，不可信（契约 A4）
    kid: str,
    body: SearchRequest,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    # 1. 查库拿知识库的真实 workspace_id 与 active 代次（不信 URL 里的 wid）
    scope = indexing.get_searchable_scope(conn, kid)
    if scope is None or scope["kb_deleted_at"] is not None:
        raise HTTPException(
            status_code=404,
            detail={"code": "not_found", "message": "知识库不存在"},
        )

    # 2. 判权：resource_workspace_id 来自查库结果，不是 URL 里的 wid。
    #    action 用成员一 policy.py 的固定词表：检索 = "kb:read"（D1 #8）
    await require(principal, scope["workspace_id"], "kb:read")

    # 3. 还没有 active 代次 → 空结果
    generation_id = scope["active_generation_id"]
    if generation_id is None:
        return {"items": []}

    # 4. 限定候选范围：该库下未删除、且已有当前版本的文档（旧版本退出当前检索）
    docs = indexing.list_searchable_documents(conn, kid)
    version_ids = [version_id for _, version_id, _ in docs]
    if not version_ids:
        return {"items": []}

    # 5. 只在授权范围内检索（红线：先限定范围，再检索，不能先全库搜再过滤）
    chunks = indexing.search_chunks(
        conn,
        generation_id,
        version_ids,
        body.query,
        body.top_k,
        mode=body.mode,
        min_score=body.min_score,
    )

    # 6. 组装返回（契约 D3）
    name_by_version = {version_id: (doc_id, name) for doc_id, version_id, name in docs}
    items = []
    for chunk in chunks:
        doc_id, name = name_by_version[chunk.document_version_id]
        items.append(
            {
                "chunk_id": chunk.id,
                "document_id": doc_id,
                "document_name": name,
                "snippet": chunk.content,  # 今天不接向量/摘要，snippet 即片段原文
                "source_position": chunk.source_position,
                # keyword 模式为 null：ILIKE 命中没有相似度含义，不编造 1.0
                "score": chunk.score,
            }
        )
    return {"items": items}
