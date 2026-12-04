"""领域实体（与 9 张表一一对应）。

这是**数据结构定义**，不是 ORM。所有层共用：
    api → services → repositories → db
              ↘ models ↙

约定：
- 时间字段用 `datetime`，ID 用 `str`（UUID 字符串）
- 可选字段用 `| None`
- 不做校验、不做业务逻辑，只描述形状
"""

from dataclasses import dataclass
from datetime import datetime


@dataclass(frozen=True)
class Workspace:
    id: str
    name: str
    created_at: datetime


@dataclass(frozen=True)
class User:
    id: str
    external_subject: str
    created_at: datetime


@dataclass(frozen=True)
class Membership:
    user_id: str
    workspace_id: str
    role: str  # admin / contributor / reader


@dataclass(frozen=True)
class KnowledgeBase:
    id: str
    workspace_id: str
    name: str
    description: str
    active_generation_id: str | None
    deleted_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class Document:
    id: str
    workspace_id: str
    kb_id: str
    logical_name: str
    current_version_id: str | None
    deleted_at: datetime | None
    created_at: datetime


@dataclass(frozen=True)
class Source:
    id: str
    workspace_id: str
    source_type: str  # upload / url
    source_locator: str
    imported_at: datetime
    source_title: str | None
    permission_note: str | None
    imported_by: str | None
    original_filename: str | None
    mime_type: str | None


@dataclass(frozen=True)
class DocumentVersion:
    id: str
    document_id: str
    source_id: str
    content_sha256: str
    version_no: int
    parse_status: (
        str  # pending / processing / ready / failed（processing 为内部态，不对外）
    )
    failure_reason: str | None  # 2B 回传的失败摘要（契约 B1 #3），成功时为空
    created_at: datetime


@dataclass(frozen=True)
class IndexGeneration:
    id: str
    kb_id: str
    generation_no: int
    config_fingerprint: str
    status: str  # building / ready / active / retired / failed
    created_at: datetime


@dataclass(frozen=True)
class IndexedChunk:
    id: str
    generation_id: str
    document_version_id: str
    chunk_no: int
    content: str
    # JSON 字符串。TXT/MD：{"char_start","char_end","section"}；
    # PDF/DOCX/HTML 另带 "source_kind":"extracted" 与 "page"/"para"/"block"，
    # 因为这三格式的偏移回不到原文件（提取后的文本与字节无线性关系）。
    source_position: str
    # 检索分数（M3-1）。keyword 模式为 None——ILIKE 命中没有"相似度"含义，
    # 不编造一个 1.0；trgm 模式为 similarity(content, query)，取值 [0, 1]。
    score: float | None = None
