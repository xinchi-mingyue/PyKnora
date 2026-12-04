"""文档版本服务（成员二 + 成员三交接点）。

职责：
- 写 `sources` / `documents` / `document_versions`（2A 负责），落原文到受控目录
- 内容规范化与 SHA-256（契约议题二，2A 与 2B 必须共用）
- 生成版本号、维护 current_version_id、按 B3 做同文档内容去重
- 状态回写：2B 调 `mark_version_status()`，2A 落 `parse_status` + `failure_reason`
- 删除的四步顺序（契约 §2 B4，见 repositories/documents.py）

交接①的边界：2A 产出 `document_version_id`，2B 消费它去切分建索引；
2B 不自行插入 `documents` 或 `sources`。

两个入口（契约附录 A）：
- `import_document()`  新文档：建 source + document + v1
- `add_version()`      已有文档：同内容返回 unchanged，不同内容建 v2
"""

from __future__ import annotations

import hashlib
import os
import shutil
import unicodedata
from pathlib import Path
from uuid import UUID, uuid4

from psycopg import Connection

from app import errors
from app.models.entities import Document, DocumentVersion, KnowledgeBase
from app.repositories import documents as document_repo
from app.repositories import jobs as jobs_repo
from app.repositories import knowledge_bases as kb_repo
from app.services import index_migration
from app.services.extract import _decode_text, extract_text
from app.services.indexing import DEFAULT_CHUNK_CFG, index_version
from app.services.parsing import EmptyDocument, ParseError, UnsupportedFormat

# 单个上传的大小上限。Day02 遗留 N5 放开多格式后，PDF / DOCX 普遍比纯文本大，
# 但切片在 worker 里做、上传本身只落盘，1 MiB 对二进制文档太紧，放宽到 10 MiB。
MAX_CONTENT_BYTES = 1024 * 1024
# 文件上传的原始字节上限。PDF / DOCX 解压前就是几 MiB，比纯文本大得多；
# 上传只落盘不解析，放宽不影响接口耗时。
MAX_FILE_BYTES = 10 * 1024 * 1024

# JSON 方式（content 是字符串）只能传纯文本：字符串里放不下一个真正的 PDF / DOCX。
TEXT_SUFFIXES = {".txt": "text/plain", ".md": "text/markdown"}
# 文件方式（multipart，原始字节）五种格式都收（FR-004：PDF / DOCX / TXT / MD / HTML）。
ALLOWED_SUFFIXES = {
    **TEXT_SUFFIXES,
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".html": "text/html",
    ".htm": "text/html",
}
# 原文落盘目录。可用 DOCUMENT_STORAGE_ROOT 覆盖——API 与 Celery worker 是两个进程，
# 必须看到同一个目录，否则 worker 取不到刚上传的原文。
STORAGE_ROOT = Path(
    os.environ.get("DOCUMENT_STORAGE_ROOT")
    or Path(__file__).resolve().parents[2] / "storage"
)

# JSON 入口的拒绝文案：不是不支持 PDF，是这个入口放不下二进制
_JSON_ONLY = (
    "JSON 方式只接收 .txt / .md 文本；PDF / DOCX / HTML 请用文件上传接口（…/files）"
)

BOM = "\ufeff"
_IDEOGRAPHIC_SPACE = 0x3000

# 对外只暴露 pending / ready / failed（契约 D3）；processing 是内部态，列表里映射回 pending
PUBLIC_STATUS = {"pending", "ready", "failed"}
INTERNAL_STATUS = PUBLIC_STATUS | {"processing"}

# 状态机：failed → processing 是重试，ready → processing 是重新处理
_ALLOWED_TRANSITIONS: dict[str, set[str]] = {
    "pending": {"processing", "ready", "failed"},
    "processing": {"ready", "failed"},
    "failed": {"processing"},
    "ready": {"processing"},
}


def _public_status(status: str) -> str:
    """对外只暴露 pending / ready / failed（契约 D3）；processing 折叠回 pending。"""
    return "pending" if status == "processing" else status


# ------------------------------------------------------------------ 哈希口径


def _fold_width(char: str) -> str:
    """全角字母/数字折半角；中文全角标点（，。（））保持原样。

    不做整段 NFKC：那会把中文标点改成半角，等于改写正文。
    """
    code = ord(char)
    if code == _IDEOGRAPHIC_SPACE:
        return " "
    if 0xFF10 <= code <= 0xFF19 or 0xFF21 <= code <= 0xFF3A or 0xFF41 <= code <= 0xFF5A:
        return chr(code - 0xFEE0)
    return char


def normalize_content(text: str) -> str:
    """规范化内容：去 BOM → 统一换行 → NFC → 折全角字母数字 → 去行尾空白 → 去首尾空白。"""
    text = text.removeprefix(BOM)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = unicodedata.normalize("NFC", text)
    text = "".join(_fold_width(char) for char in text)
    return "\n".join(line.rstrip() for line in text.split("\n")).strip()


def content_sha256(text: str) -> str:
    """规范化内容的 SHA-256（小写 hex），存 document_versions.content_sha256。"""
    return hashlib.sha256(normalize_content(text).encode("utf-8")).hexdigest()


# ------------------------------------------------------------------ 原文落盘


def _write_original(
    workspace_id: str, document_id: str, version_id: str, suffix: str, data: bytes
) -> str:
    """把**原始字节**写到 storage/{wid}/{did}/{vid}/original{ext}，返回相对 key。

    盘上存的是上传时的原样字节（PDF 还是 PDF，DOCX 还是 zip），不做任何转换；
    文本在读取时由 `read_original()` 经 `extract_text()` 现取。

    磁盘上的文件名固定，不用客户端传的名字，避免路径注入；
    `source_locator` 只存相对 key，绝对路径不进库。
    """
    relative = Path(workspace_id) / document_id / version_id / f"original{suffix}"
    root = STORAGE_ROOT.resolve()
    target = (root / relative).resolve()
    if root not in target.parents:
        raise errors.invalid_input("非法的存储路径")

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    return relative.as_posix()


def _as_uuid_or_none(value: str | None) -> str | None:
    """假鉴权桩里 user_id 可能不是 UUID；不是就记空，避免外键报错变成 500。"""
    if not value:
        return None
    try:
        UUID(value)
    except (TypeError, ValueError):
        return None
    return value


def _validate_upload(
    filename: str, data: bytes, allowed: dict[str, str], unsupported: str
) -> tuple[str, str]:
    """导入/追加版本共用同一套校验，返回 (小写扩展名, 提取出的文本)。

    两个入口各写一份校验，迟早出现"新版本能传 PDF、新文档不能"的不一致。

    上传时就提取一次文本，是为了算 `content_sha256`（契约议题二：规范化内容的摘要）——
    同内容的判定（B3）必须对五种格式一视同仁，所以摘要只能基于提取后的文本，不能基于原始字节
    （同一个 DOCX 重新压缩，字节全变、文本不变，不该算新版本）。
    解析失败在这里拦成 4xx，不让坏文件进队列。
    """
    suffix = Path(filename).suffix.lower()
    if suffix not in allowed:
        raise errors.unsupported_media_type(unsupported)
    limit = MAX_CONTENT_BYTES if suffix in TEXT_SUFFIXES else MAX_FILE_BYTES
    if len(data) > limit:
        raise errors.payload_too_large(f"文件超过上限 {limit} 字节")

    if suffix in TEXT_SUFFIXES:
        text = _decode_text(data)
        # NUL 只出现在二进制里。放进来的话，写片段时才会被 PostgreSQL 的 text 列拒绝，
        # 用户看到的是一个莫名其妙的 indexing_failed，不知道是自己传错了文件。
        if "\x00" in text:
            raise errors.invalid_input(
                f"文件不是有效的文本文件（{suffix} 里出现了二进制内容）"
            )
    else:
        try:
            text = extract_text(data, filename).text
        except UnsupportedFormat as exc:
            raise errors.unsupported_media_type(str(exc)) from exc
        except (EmptyDocument, ParseError) as exc:
            raise errors.invalid_input(f"文档无法解析：{exc}") from exc

    if not text.strip():
        raise errors.invalid_input("content 不能为空")
    return suffix, text


def _discard_original(relative_key: str) -> None:
    """事务回滚后清掉已经落盘的文件，避免 storage 里出现库中无记录的孤儿。"""
    shutil.rmtree(STORAGE_ROOT / relative_key.rsplit("/", 1)[0], ignore_errors=True)


def read_original(conn: Connection, version_id: str) -> dict:
    """2B 的入口：按 version_id 取原文与来源信息（交接①第 1、2 条）。

    返回：
        {version_id, document_id, workspace_id, version_no, content_sha256,
         filename, mime_type, content}

    为什么不让 2B 自己读文件：`source_locator` 是相对 key，
    解析基准、越界校验、编码都在 2A 这一处；两处各写一遍必然出现一份漏校验。
    """
    bundle = document_repo.get_version_bundle(conn, version_id)
    if bundle is None or bundle["deleted_at"] is not None:
        raise errors.not_found("文档版本不存在")

    root = STORAGE_ROOT.resolve()
    target = (root / bundle["source_locator"]).resolve()
    if root not in target.parents:
        raise errors.invalid_input("非法的存储路径")
    if not target.is_file():
        # 库里有记录、盘上没文件：属于服务端数据不一致，2B 应把它标 failed
        raise errors.not_found("原文文件缺失")

    return {
        "version_id": bundle["version_id"],
        "document_id": bundle["document_id"],
        "workspace_id": bundle["workspace_id"],
        "version_no": bundle["version_no"],
        "content_sha256": bundle["content_sha256"],
        "filename": bundle["original_filename"],
        "mime_type": bundle["mime_type"],
        # 盘上是原始字节；TXT/MD 解码、PDF/DOCX/HTML 提取，都在这一处完成。
        # 偏移相对这份提取后的文本（见 extract.py 的"位置语义"）。
        "content": extract_text(target.read_bytes(), bundle["original_filename"]).text,
    }


# ------------------------------------------------------------------ 业务操作


def _index_new_version(
    conn: Connection,
    kb: KnowledgeBase,
    version_id: str,
    filename: str,
    content: str,
) -> str:
    """交付①：把刚建好的版本交给 2B 切分，并写入当前代次；返回回写后的状态。

    为什么在这里调：
    - 2A 负责产出 `document_version_id`，2B 消费它切分建索引（契约交接①）；
    - 新库还没有任何代次时，先建 G1、写完这一份再校验并激活——
      `validate_generation` 要求该库每个未删除文档的当前版本都有片段，
      此刻只有这一份，正好满足；
    - 已有 active 代次时直接写入该代次：换内容 = 新版本，不新开代次
      （契约 B：v2 与 G2 不是一回事）。
    """
    generation_id = kb.active_generation_id
    created = generation_id is None
    if created:
        generation_id = index_migration.start_generation(
            conn, kb.id, index_migration.config_fingerprint(DEFAULT_CHUNK_CFG)
        )

    index_version(
        conn,
        generation_id=generation_id,
        document_version_id=version_id,
        parsed_text=content,
        filename=filename,
        cfg=DEFAULT_CHUNK_CFG,
    )

    if created:
        index_migration.validate_generation(conn, generation_id)
        index_migration.activate_generation(conn, kb.id, generation_id)

    # 交付①第 3 条：2B 的切片已经同步完成，状态回写由 2A 落库。
    # 不写这一行的话，文档会永远停在 pending（列表看起来“没处理完”），
    # 但片段其实已经可检索——状态与实际不一致。
    mark_version_status(conn, version_id, "ready")
    return "ready"


def import_document(
    conn: Connection,
    kb: KnowledgeBase,
    filename: str,
    data: bytes,
    imported_by: str | None,
    *,
    allowed: dict[str, str] = TEXT_SUFFIXES,
    unsupported: str = _JSON_ONLY,
) -> dict:
    """契约 D1 #5 / D3：落原文 + 写 sources → documents → document_versions(v1)。

    `data` 是上传的原始字节；`allowed` 限定扩展名（JSON 入口只收纯文本，文件入口五种都收）。

    返回 {"document_id", "version_id", "version_no", "status"}；
    状态先写 pending，等 2B 处理后回传 ready/failed（契约 B1）。
    """
    suffix, text = _validate_upload(filename, data, allowed, unsupported)

    document_id = str(uuid4())
    version_id = str(uuid4())
    relative_key = _write_original(
        kb.workspace_id, document_id, version_id, suffix, data
    )

    try:
        source = document_repo.create_source(
            conn,
            workspace_id=kb.workspace_id,
            source_locator=relative_key,
            mime_type=allowed[suffix],
            imported_by=_as_uuid_or_none(imported_by),
            source_title=Path(filename).name,
            original_filename=Path(filename).name,
        )
        document = document_repo.create_document(
            conn, document_id, kb.workspace_id, kb.id, Path(filename).name
        )
        version = document_repo.create_version(
            conn,
            version_id,
            document.id,
            source.id,
            content_sha256(text),
            parse_status="pending",
        )
        document_repo.set_current_version(conn, document.id, version.id)
    except Exception:
        # 事务会回滚，但已经落盘的文件要自己收拾
        _discard_original(relative_key)
        raise

    # 交付①：切分建索引改走异步入库（Day04 契约 C3）。
    # 延迟导入：ingestion_service 要用本模块的 read_original / _index_new_version。
    from app.services import ingestion_service

    job = ingestion_service.register_and_enqueue(
        conn,
        workspace_id=kb.workspace_id,
        document_id=document.id,
        document_version_id=version.id,
    )
    # 投递后重新读版本：eager 模式下任务已同步跑完，状态可能已是 ready / failed
    version = document_repo.get_version(conn, version.id) or version

    return {
        "document_id": document.id,
        "version_id": version.id,
        "version_no": version.version_no,
        "status": _public_status(version.parse_status),
        "job_id": job["job_id"],
    }


def add_version(
    conn: Connection,
    document: Document,
    filename: str,
    data: bytes,
    imported_by: str | None,
    *,
    allowed: dict[str, str] = TEXT_SUFFIXES,
    unsupported: str = _JSON_ONLY,
) -> dict:
    """契约附录 A（缺口 G2）：给已有文档追加版本，按 B3 先去重。

    - 同内容（规范化后 SHA-256 相同）：不建版本、不落新文件，返回 result=unchanged
    - 新内容：建新 source + 新版本（version_no = max+1），并把 current_version_id 指过去
    """
    suffix, text = _validate_upload(filename, data, allowed, unsupported)
    digest = content_sha256(text)

    existing = document_repo.get_version_by_sha(conn, document.id, digest)
    if existing is not None:
        return {
            "result": "unchanged",
            "document_id": document.id,
            "version_id": existing.id,
            "version_no": existing.version_no,
            "status": _public_status(existing.parse_status),
            "job_id": None,
        }

    version_id = str(uuid4())
    relative_key = _write_original(
        document.workspace_id, document.id, version_id, suffix, data
    )

    try:
        source = document_repo.create_source(
            conn,
            workspace_id=document.workspace_id,
            source_locator=relative_key,
            original_filename=Path(filename).name,
            mime_type=allowed[suffix],
            imported_by=_as_uuid_or_none(imported_by),
            source_title=Path(filename).name,
        )
        version = document_repo.create_version(
            conn,
            version_id,
            document.id,
            source.id,
            digest,
            parse_status="pending",
        )
        document_repo.set_current_version(conn, document.id, version.id)
        # 交付①：新版本也要切分建索引，否则检索只找得到旧版本——
        # Day04 起改走异步入库，在下面投递
    except Exception:
        _discard_original(relative_key)
        raise

    from app.services import ingestion_service

    job = ingestion_service.register_and_enqueue(
        conn,
        workspace_id=document.workspace_id,
        document_id=document.id,
        document_version_id=version.id,
    )
    version = document_repo.get_version(conn, version.id) or version

    return {
        "result": "created",
        "document_id": document.id,
        "version_id": version.id,
        "version_no": version.version_no,
        "status": _public_status(version.parse_status),
        "job_id": job["job_id"],
    }


def retry_document(conn: Connection, document: Document) -> dict:
    """契约 D1 #14（缺口 G4）：重试当前失败版本。

    - 只允许 `current_version_id` 处于 failed；其他状态返回 409，
      避免把一次成功索引重跑成“处理中”；
    - 复用原 `version_id`、原 source 和盘上原文，不新增版本（AC-03）；
    - 状态走 `failed → processing → ready/failed`；重新处理失败时
      把原因写回版本并返回 `status=failed`，不让接口抛 500。
    """
    if not document.current_version_id:
        raise errors.conflict("文档没有可重试的版本")

    version = document_repo.get_version(conn, document.current_version_id)
    if version is None:
        raise errors.conflict("文档没有可重试的版本")
    if version.parse_status != "failed":
        raise errors.conflict(
            f"只有 failed 版本可以重试，当前状态：{version.parse_status}"
        )

    kb = kb_repo.get_kb(conn, document.kb_id)
    if kb is None:
        raise errors.not_found("知识库不存在")

    mark_version_status(conn, version.id, "processing")
    try:
        # 用 savepoint 包住重新切片：写库失败时先回滚到 savepoint，
        # 再落 failed；否则连接事务已中止，mark_version_status 也会失败。
        with conn.transaction():
            original = read_original(conn, version.id)
            _index_new_version(
                conn,
                kb,
                version.id,
                original["filename"],
                original["content"],
            )
    except Exception as exc:  # noqa: BLE001 - 重新处理的任何失败都要落版本状态，不能抛 500
        reason = str(exc)[:500] or exc.__class__.__name__
        mark_version_status(conn, version.id, "failed", reason)
        _sync_job_status(conn, version.id, "failed", error_message=reason)
        return {
            "document_id": document.id,
            "version_id": version.id,
            "status": "failed",
            "failure_reason": reason,
        }

    _sync_job_status(conn, version.id, "ready")
    return {
        "document_id": document.id,
        "version_id": version.id,
        "status": "ready",
    }


def _sync_job_status(
    conn: Connection, version_id: str, status: str, *, error_message: str | None = None
) -> None:
    """Day04 契约 C6：G4 重试改了版本状态，同一版本的 job 要跟着对齐。

    否则会出现"文档已 ready、GET /jobs/{id} 还显示 failed"。没有 job 行就不做。
    """
    job = jobs_repo.get_job_by_version_id(conn, version_id)
    if job is not None:
        jobs_repo.mark_job(conn, job["job_id"], status, error_message=error_message)


def mark_version_status(
    conn: Connection,
    version_id: str,
    status: str,
    failure_reason: str | None = None,
) -> DocumentVersion:
    """交接①第 3 条：2B 判定结果 → 2A 落库。

    调用方是成员三的处理流程，不是 HTTP 路由（契约没有这条路径）：
        mark_version_status(conn, version_id, "ready")
        mark_version_status(conn, version_id, "failed", "PDF 解析失败：加密文档")

    规则：
    - 状态只允许 pending / processing / ready / failed
    - 转移必须合法（见 _ALLOWED_TRANSITIONS），非法转移抛 400 而不是静默写坏状态
    - failed 必须给出原因；ready / processing 会清空历史原因
    """
    if status not in INTERNAL_STATUS:
        raise errors.invalid_input(f"未知状态：{status}")

    version = document_repo.get_version(conn, version_id)
    if version is None:
        raise errors.not_found("文档版本不存在")

    current = version.parse_status
    if status != current and status not in _ALLOWED_TRANSITIONS.get(current, set()):
        raise errors.invalid_input(f"非法状态转移：{current} → {status}")

    reason = (failure_reason or "").strip() or None
    if status == "failed" and reason is None:
        raise errors.invalid_input("failed 状态必须给出 failure_reason")

    updated = document_repo.update_parse_status(
        conn,
        version_id,
        status,
        reason if status == "failed" else None,
    )
    if updated is None:  # 查到了又更新不到，只可能是并发删除
        raise errors.not_found("文档版本不存在")
    return updated


def list_documents(conn: Connection, kb: KnowledgeBase) -> list[dict]:
    """列表对外只暴露三种状态，processing 映射回 pending（契约 D3）。"""
    rows = document_repo.list_documents(conn, kb.id)
    for row in rows:
        if row.get("latest_status"):
            row["latest_status"] = _public_status(row["latest_status"])
    return rows


def get_document_or_404(conn: Connection, document_id: str) -> Document:
    """未删除才算存在；已逻辑删除的文档按契约 A2 统一 404。"""
    document = document_repo.get_document(conn, document_id)
    if document is None:
        raise errors.not_found("文档不存在")
    return document


def get_document_detail(conn: Connection, document_id: str) -> dict:
    """Day04 补 G5：单文档详情。状态用与列表一致的对外口径（processing → pending）。"""
    detail = document_repo.get_document_detail(conn, document_id)
    if detail is None:
        raise errors.not_found("文档不存在")
    if detail.get("latest_status"):
        detail["latest_status"] = _public_status(detail["latest_status"])
    return detail


def delete_document(conn: Connection, document: Document) -> None:
    """契约附录 A（缺口 G3）：单文档删除，按 B4 四步走。

    ①②③ 必须执行——只做逻辑删除而留着片段，等于“删了还能搜到”（AUTH-10）。
    """
    document_repo.delete_document_cascade(conn, document.id)


def list_versions(conn: Connection, document_id: str) -> list[dict]:
    """版本历史；摘要只返回前缀，避免整串刷屏。"""
    versions: list[DocumentVersion] = document_repo.list_versions(conn, document_id)
    return [
        {
            "version_id": version.id,
            "version_no": version.version_no,
            "sha256_prefix": version.content_sha256[:12],
            "status": _public_status(version.parse_status),
            "failure_reason": version.failure_reason,
            "source_id": version.source_id,
            "created_at": version.created_at,
        }
        for version in versions
    ]
