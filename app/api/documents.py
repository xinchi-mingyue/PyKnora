"""文档接口（契约 D1 第 5～7 条 + 附录 A 的 G2/G3，成员二 + 成员三）。

这些路径跨了两个前缀（.../documents 与 /documents/{did}/...），
一个固定 prefix 覆盖不了，所以本文件前缀为空、在每条路径上写全路径。

两个入口必须分开（契约附录 A）：
- `POST /workspaces/{wid}/knowledge-bases/{kid}/documents` 建**新文档**
- `POST /documents/{did}/versions` 给**已有文档**加版本，同内容返回 unchanged（B3）

成员三接上处理流程后，调 service 的 `mark_version_status()` 回传状态；
HTTP 层不开放状态回写接口——契约没有这条路径，也不该让客户端改状态。
"""

from uuid import UUID

from fastapi import APIRouter, Depends, Response, UploadFile, status
from psycopg import Connection
from pydantic import BaseModel, Field

from app import errors
from app.auth.identity import Principal, get_principal
from app.auth.policy import require
from app.db import get_db
from app.models.entities import Document
from app.services import document_versions as document_service
from app.services import knowledge_bases as kb_service
from app.services.document_versions import MAX_FILE_BYTES

router = APIRouter(prefix="", tags=["documents"])


class DocumentImport(BaseModel):
    """JSON 方式：`content` 是文本，只收 .txt / .md（契约 D3）。

    PDF / DOCX / HTML 走文件上传接口 `POST .../documents/files`（Day02 遗留 N5）：
    JSON 字符串里放不下一个真正的二进制文件。
    """

    filename: str = Field(min_length=1)
    content: str
    source_type: str = "upload"


@router.post(
    "/workspaces/{wid}/knowledge-bases/{kid}/documents",
    status_code=status.HTTP_202_ACCEPTED,
    summary="导入文档（契约 D1 #5 / D3）",
)
async def import_document(
    wid: UUID,
    kid: UUID,
    body: DocumentImport,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    if body.source_type != "upload":
        raise errors.invalid_input("今日只支持 source_type=upload")

    kb = kb_service.get_in_workspace(conn, str(wid), str(kid))
    await require(principal, kb.workspace_id, "document:write")

    return document_service.import_document(
        conn,
        kb,
        body.filename,
        body.content.encode("utf-8"),
        imported_by=principal.user_id,
    )


@router.post(
    "/workspaces/{wid}/knowledge-bases/{kid}/documents/files",
    status_code=status.HTTP_202_ACCEPTED,
    summary="上传文件导入文档（PDF / DOCX / TXT / MD / HTML，FR-004）",
)
async def import_document_file(
    wid: UUID,
    kid: UUID,
    file: UploadFile,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    """Day02 遗留 N5：multipart 文件上传，五种格式。

    与 JSON 入口的差别只有两处：数据来自文件、允许的扩展名是五种。
    落盘、建版本、投递入库走同一个 `import_document()`，不另写一套。
    """
    kb = kb_service.get_in_workspace(conn, str(wid), str(kid))
    await require(principal, kb.workspace_id, "document:write")

    data = await file.read(MAX_FILE_BYTES + 1)
    return document_service.import_document(
        conn,
        kb,
        file.filename or "",
        data,
        imported_by=principal.user_id,
        allowed=document_service.ALLOWED_SUFFIXES,
        unsupported="当前支持 PDF / DOCX / TXT / MD / HTML",
    )


@router.post(
    "/documents/{did}/versions",
    status_code=status.HTTP_202_ACCEPTED,
    summary="给已有文档追加版本（契约附录 A / 缺口 G2）",
)
async def add_document_version(
    did: UUID,
    body: DocumentImport,
    response: Response,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    """同内容 → 200 + `result=unchanged`（契约 B3 / AC-03）；新内容 → 202 + `result=created`。"""
    if body.source_type != "upload":
        raise errors.invalid_input("今日只支持 source_type=upload")

    document: Document = document_service.get_document_or_404(conn, str(did))
    # did 的归属从库里查，不信任 URL（契约 A4）
    await require(principal, document.workspace_id, "document:write")

    result = document_service.add_version(
        conn,
        document,
        body.filename,
        body.content.encode("utf-8"),
        imported_by=principal.user_id,
    )
    if result["result"] == "unchanged":
        response.status_code = status.HTTP_200_OK
    return result


@router.post(
    "/documents/{did}/versions/files",
    status_code=status.HTTP_202_ACCEPTED,
    summary="上传文件给已有文档追加版本（PDF / DOCX / TXT / MD / HTML）",
)
async def add_document_version_file(
    did: UUID,
    response: Response,
    file: UploadFile,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    """与 JSON 入口同一套语义：同内容 → 200 + unchanged；新内容 → 202 + created。"""
    document: Document = document_service.get_document_or_404(conn, str(did))
    await require(principal, document.workspace_id, "document:write")

    data = await file.read(MAX_FILE_BYTES + 1)
    result = document_service.add_version(
        conn,
        document,
        file.filename or "",
        data,
        imported_by=principal.user_id,
        allowed=document_service.ALLOWED_SUFFIXES,
        unsupported="当前支持 PDF / DOCX / TXT / MD / HTML",
    )
    if result["result"] == "unchanged":
        response.status_code = status.HTTP_200_OK
    return result


@router.post(
    "/documents/{did}/retry",
    summary="重试失败版本（契约 D1 #14 / 缺口 G4）",
)
async def retry_document(
    did: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    """只接受 `failed` 的当前版本；重新切片成功返回 `ready`，失败返回原因。"""
    document: Document = document_service.get_document_or_404(conn, str(did))
    await require(principal, document.workspace_id, "document:write")
    return document_service.retry_document(conn, document)


@router.get(
    "/workspaces/{wid}/knowledge-bases/{kid}/documents",
    summary="列出文档与最新状态（契约 D1 #6）",
)
async def list_documents(
    wid: UUID,
    kid: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> list[dict]:
    kb = kb_service.get_in_workspace(conn, str(wid), str(kid))
    await require(principal, kb.workspace_id, "document:read")
    return document_service.list_documents(conn, kb)


@router.get(
    "/documents/{did}",
    summary="文档详情（Day04 补 G5）",
)
async def get_document(
    did: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> dict:
    """Day02 遗留 G5：联调时看不到单文档状态，只能翻列表。

    归属从库里查，不信任 URL；已删除文档统一 404（`get_document_or_404` 的口径）。
    """
    document: Document = document_service.get_document_or_404(conn, str(did))
    await require(principal, document.workspace_id, "document:read")
    return document_service.get_document_detail(conn, str(did))


@router.get(
    "/documents/{did}/versions",
    summary="查看文档版本历史（契约 D1 #7）",
)
async def list_document_versions(
    did: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> list[dict]:
    document: Document = document_service.get_document_or_404(conn, str(did))
    # did 的归属工作区必须从库里查，不能信任 URL（契约 A4）
    await require(principal, document.workspace_id, "document:read")
    return document_service.list_versions(conn, document.id)


@router.delete(
    "/documents/{did}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="删除文档（契约附录 A / 缺口 G3）",
)
async def delete_document(
    did: UUID,
    principal: Principal = Depends(get_principal),
    conn: Connection = Depends(get_db),
) -> Response:
    """按 B4 四步：解指针 → 删片段 → 删版本 → 逻辑删文档，同一事务。"""
    document: Document = document_service.get_document_or_404(conn, str(did))
    await require(principal, document.workspace_id, "document:write")
    document_service.delete_document(conn, document)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
