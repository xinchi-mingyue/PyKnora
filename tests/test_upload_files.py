"""Day02 遗留 N5：PDF / DOCX / HTML 上传（FR-004）。

守四件事：
1. 三种二进制格式走文件接口后能真正变成可检索的片段（不是只存了下来）；
2. 盘上存的是原始字节——盘上若存提取后的文本，原文就永久丢了，换解析器也没法重跑；
3. 同内容判定基于提取后的文本：同一份 DOCX 重新打包，字节全变，仍应判 unchanged；
4. 坏文件在上传时就被 4xx 拦住，不进队列、不留孤儿文件。

样例来自 tests/fixtures/docs/build_samples.py，可重复生成。
"""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path

import psycopg
import pytest

from app.services import document_versions as document_service
from tests.conftest import _dsn
from tests.test_kb_documents import _create_kb, _headers

FIXTURES = Path(__file__).parent / "fixtures" / "docs"
DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _read(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def _files_url(kb: dict) -> str:
    return (
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents/files"
    )


def _upload(client, tokens, kb, name: str, data: bytes | None = None):
    return client.post(
        _files_url(kb),
        headers=_headers(tokens),
        files={
            "file": (
                name,
                data if data is not None else _read(name),
                "application/octet-stream",
            )
        },
    )


def _search(client, tokens, kb, query: str) -> list[dict]:
    response = client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/search",
        headers=_headers(tokens),
        json={"query": query, "top_k": 5},
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


@pytest.mark.parametrize(
    ("name", "query"),
    [
        ("sample.pdf", "Travel Reimbursement"),
        ("sample.docx", "住宿标准"),
        ("sample.html", "住宿费"),
    ],
)
def test_binary_file_becomes_searchable(client, tokens, ids, name, query):
    kb = _create_kb(client, tokens, ids)
    response = _upload(client, tokens, kb, name)

    assert response.status_code == 202, response.text
    body = response.json()
    assert body["status"] == "ready"  # eager 模式：投递即同步入库
    assert body["job_id"]

    # 只看"状态是 ready"不够——状态是回写出来的，片段才是事实
    items = _search(client, tokens, kb, query)
    assert items, "上传后检索不到任何片段"
    assert {item["document_name"] for item in items} == {name}
    # 引用要能按偏移取回原文：偏移与内容不一致时这里会取到别的段落
    assert query in items[0]["snippet"] or any(
        query in item["snippet"] for item in items
    )


def test_original_on_disk_is_raw_bytes(client, tokens, ids):
    """盘上必须是上传时的原样字节，不能是提取后的文本。"""
    kb = _create_kb(client, tokens, ids)
    imported = _upload(client, tokens, kb, "sample.docx").json()

    with psycopg.connect(_dsn()) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT s.source_locator, s.mime_type FROM sources s"
            " JOIN document_versions v ON v.source_id = s.id WHERE v.id = %s",
            (imported["version_id"],),
        )
        locator, mime = cur.fetchone()

    assert mime == DOCX_MIME
    on_disk = (document_service.STORAGE_ROOT / locator).read_bytes()
    assert on_disk == _read("sample.docx")
    assert zipfile.is_zipfile(io.BytesIO(on_disk))


def test_dedup_uses_extracted_text_not_bytes(client, tokens, ids):
    """同一份 DOCX 重新打包：字节全变、文本不变 → unchanged。"""
    kb = _create_kb(client, tokens, ids)
    v1 = _upload(client, tokens, kb, "policy.docx", _read("sample.docx")).json()

    rebuilt = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(_read("sample.docx"))) as src,
        zipfile.ZipFile(rebuilt, "w", zipfile.ZIP_STORED) as dst,
    ):
        for info in src.infolist():
            dst.writestr(info.filename, src.read(info.filename))
    assert rebuilt.getvalue() != _read("sample.docx")

    response = client.post(
        f"/documents/{v1['document_id']}/versions/files",
        headers=_headers(tokens),
        files={"file": ("policy.docx", rebuilt.getvalue(), "application/octet-stream")},
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"] == "unchanged"
    assert response.json()["version_id"] == v1["version_id"]


def test_json_entry_still_rejects_binary_formats(client, tokens, ids):
    """JSON 入口放不下二进制：给它 .pdf 仍是 415，并指向文件接口。"""
    kb = _create_kb(client, tokens, ids)
    response = client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        headers=_headers(tokens),
        json={"filename": "a.pdf", "content": "x"},
    )
    assert response.status_code == 415
    assert "files" in response.json()["message"]


@pytest.mark.parametrize(
    ("name", "data", "status", "code"),
    [
        ("policy.doc", b"\xd0\xcf\x11\xe0", 415, "unsupported_media_type"),
        ("policy.exe", b"MZ\x90\x00", 415, "unsupported_media_type"),
        # 改了扩展名的 .doc：扩展名合法，但内容解不开
        ("policy.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\xba\xae", 400, "invalid_input"),
        ("policy.pdf", b"%PDF-1.4 not really a pdf", 400, "invalid_input"),
        # 文本文件里混进二进制：以前要等 worker 才报 indexing_failed
        ("policy.md", b"ok\x00binary", 400, "invalid_input"),
        # 整份 HTML 只有 script：剥掉标签后没有正文
        (
            "policy.html",
            b"<html><script>var a=1;</script></html>",
            400,
            "invalid_input",
        ),
    ],
)
def test_bad_files_are_rejected_at_upload(
    client, tokens, ids, name, data, status, code
):
    kb = _create_kb(client, tokens, ids)
    response = _upload(client, tokens, kb, name, data)

    assert response.status_code == status, response.text
    assert response.json()["code"] == code


def test_rejected_upload_leaves_no_orphan_file(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    before = set(document_service.STORAGE_ROOT.rglob("original*"))

    assert (
        _upload(client, tokens, kb, "policy.pdf", b"%PDF-1.4 broken").status_code == 400
    )

    assert set(document_service.STORAGE_ROOT.rglob("original*")) == before


def test_file_entry_requires_a_file(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    response = client.post(_files_url(kb), headers=_headers(tokens))
    assert response.status_code == 422
    assert response.json()["code"] == "validation_error"


def test_file_entry_enforces_authorization(client, tokens, ids):
    """工作区 B 的读者往工作区 A 的库上传：写操作被拒统一 403（契约 A2）。"""
    kb = _create_kb(client, tokens, ids)
    outsider = {"admin_a": tokens["user_b"]}
    response = _upload(client, outsider, kb, "sample.pdf")
    assert response.status_code == 403


def test_oversized_file_is_413(client, tokens, ids, monkeypatch):
    monkeypatch.setattr(document_service, "MAX_FILE_BYTES", 16)
    kb = _create_kb(client, tokens, ids)
    response = _upload(client, tokens, kb, "policy.pdf", b"%PDF-1.4 " + b"x" * 64)

    assert response.status_code == 413
    assert response.json()["code"] == "payload_too_large"


def test_read_original_extracts_from_raw_bytes(client, tokens, ids):
    """worker / 重试 / 代次迁移拿到的 `content` 是提取后的文本，不是字节。"""
    kb = _create_kb(client, tokens, ids)
    imported = _upload(client, tokens, kb, "sample.html").json()

    with psycopg.connect(_dsn()) as conn:
        bundle = document_service.read_original(conn, imported["version_id"])

    assert bundle["content"].startswith("# 差旅报销制度")
    assert bundle["mime_type"] == "text/html"
    assert os.environ.get("DATABASE_URL")  # 连的就是隔离库，没有回退到共享库
