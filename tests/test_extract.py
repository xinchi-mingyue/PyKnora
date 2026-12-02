"""三格式提取层测试（PDF / DOCX / HTML）。

================================================================================
这组测试在守什么
================================================================================
不是"能跑通"，是三件会静默出错的事：

1. 偏移与内容必须一致 —— text[cs:ce] == content。这条在切分层也有，
   但那时 text 已经是字符串；这里多了一层"字节怎么变成字符串"，错在提取层
   的话，切分层的断言照样全绿。
2. PDF 跨页时 char_start 必须是**全文偏移**。逐页各自算偏移的写法，
   第 2 页首片的 char_start 会是页内偏移（0 或很小的数），下游取到第 1 页
   的内容，而且不报错。断言"第 2 页首片起点不小于第 2 页在全文中的起点"
   专抓这个。
3. HTML 的 script / style 不能进正文。它们会"有出处"地命中检索词，
   比搜不到更难排查。

样例来自 tests/fixtures/docs/build_samples.py，可重复生成。
"""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from app.services.chunking import split
from app.services.extract import Locator, extract_text
from app.services.parsing import (
    EmptyDocument,
    ParseError,
    UnsupportedFormat,
    parse_text,
)

FIXTURES = Path(__file__).parent / "fixtures" / "docs"


def _extract(name: str):
    return extract_text((FIXTURES / name).read_bytes(), name)


def _chain(name: str, **split_kwargs):
    """字节 → 文本 → Block → Chunk，一条链路走完。"""
    ex = _extract(name)
    blocks = parse_text(ex.text, name)
    chunks = split(
        blocks,
        ex.text,
        position_kind=ex.locator.kind,
        page_starts=ex.locator.page_starts,
        **split_kwargs,
    )
    return ex, blocks, chunks


# ---------------------------------------------------------------------------
# 共性：偏移恒等、顺序、非空
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ["sample.pdf", "sample.docx", "sample.html"])
def test_offsets_match_content(name: str) -> None:
    ex, _blocks, chunks = _chain(name, max_chars=60, overlap=0)
    assert chunks
    for chunk in chunks:
        assert ex.text[chunk.char_start : chunk.char_end] == chunk.content


@pytest.mark.parametrize("name", ["sample.pdf", "sample.docx", "sample.html"])
def test_chunks_do_not_go_backwards(name: str) -> None:
    _ex, _blocks, chunks = _chain(name, max_chars=60, overlap=0)
    starts = [c.char_start for c in chunks]
    assert starts == sorted(starts)
    assert len(set(starts)) == len(starts)


@pytest.mark.parametrize("name", ["sample.pdf", "sample.docx", "sample.html"])
def test_extracted_text_is_not_empty(name: str) -> None:
    ex = _extract(name)
    assert len(ex.text.strip()) > 20
    assert ex.locator.kind in {"pdf", "docx", "html"}


# ---------------------------------------------------------------------------
# 纯文本：编码探测
# ---------------------------------------------------------------------------


def test_utf8_text() -> None:
    ex = extract_text("# 差旅制度\n正文".encode(), "a.md")
    assert "差旅制度" in ex.text
    assert ex.locator.kind == "text"


def test_gb18030_text() -> None:
    # 制度文档很多是 GBK 存的。先试 UTF-8 失败才回落，顺序不能反
    ex = extract_text("# 差旅制度\n住宿标准".encode("gb18030"), "a.txt")
    assert "差旅制度" in ex.text
    assert "住宿标准" in ex.text


def test_utf8_bom_is_stripped() -> None:
    import codecs

    ex = extract_text(codecs.BOM_UTF8 + "差旅制度".encode(), "a.txt")
    assert ex.text == "差旅制度"


def test_undecodable_bytes_raise() -> None:
    with pytest.raises(ParseError) as err:
        extract_text(b"\xff\xff\xff\xff", "a.txt")
    assert "编码" in str(err.value)


def test_str_input_is_rejected() -> None:
    # 传字符串说明调用方已经自己 decode 过了，PDF 上这么干就是乱码
    with pytest.raises(ParseError) as err:
        extract_text("差旅制度", "a.pdf")  # type: ignore[arg-type]
    assert "字节" in str(err.value)


# ---------------------------------------------------------------------------
# DOCX：标题样式与表格
# ---------------------------------------------------------------------------


def test_docx_heading_style_becomes_hash() -> None:
    # Word 的 Heading1 在 XML 里没有 #，必须转成 # 才能被解析层识别为标题
    ex = _extract("sample.docx")
    assert ex.text.startswith("# 差旅报销制度")
    assert "## 住宿标准" in ex.text


def test_docx_sections_are_recognized() -> None:
    _ex, blocks, chunks = _chain("sample.docx")
    sections = {c.section for c in chunks}
    assert "住宿标准" in sections
    assert "报销流程" in sections


def test_docx_table_cells_do_not_merge() -> None:
    # 一把 root.iter("w:p") 会把单元格挨在一起，变成"城市等级每晚上限"
    ex, blocks, _chunks = _chain("sample.docx")
    assert "城市等级每晚上限" not in ex.text
    assert "城市等级" in [b.text for b in blocks]
    assert "每晚上限" in [b.text for b in blocks]


def test_docx_carries_paragraph_number() -> None:
    _ex, _blocks, chunks = _chain("sample.docx")
    assert all(c.source_kind == "extracted" for c in chunks)
    assert all(isinstance(c.para, int) and c.para >= 1 for c in chunks)
    assert [c.para for c in chunks] == sorted(c.para for c in chunks)
    assert "para" in chunks[0].source_position


# ---------------------------------------------------------------------------
# HTML：script / style 与实体
# ---------------------------------------------------------------------------


def test_html_script_is_skipped() -> None:
    ex = _extract("sample.html")
    assert "SCRIPT_TOKEN_5678" not in ex.text
    assert "STYLE_TOKEN_1234" not in ex.text
    assert "console.log" not in ex.text


def test_html_entities_are_decoded() -> None:
    ex = _extract("sample.html")
    # &amp; 不解码的话，正文里是字面量 "&amp;"，检索 "交通费 & 住宿费" 命中不了
    assert "交通费 & 住宿费" in ex.text
    assert "&amp;" not in ex.text


def test_html_heading_becomes_hash() -> None:
    ex = _extract("sample.html")
    assert ex.text.startswith("# 差旅报销制度")
    assert "## 报销范围" in ex.text


def test_html_carries_block_number() -> None:
    _ex, _blocks, chunks = _chain("sample.html")
    assert all(c.block is not None for c in chunks)
    assert [c.block for c in chunks] == sorted(c.block for c in chunks)


# ---------------------------------------------------------------------------
# PDF：跨页偏移与两类空文件
# ---------------------------------------------------------------------------


def test_pdf_extracts_both_pages() -> None:
    ex = _extract("sample.pdf")
    assert "Travel Reimbursement Policy" in ex.text
    assert "five business days" in ex.text
    assert len(ex.locator.page_starts) == 2


def test_pdf_page_starts_are_absolute_offsets() -> None:
    ex = _extract("sample.pdf")
    first, second = ex.locator.page_starts
    assert first == 0
    # 第 2 页起点必须大于第 1 页文本长度，否则说明记的是页内偏移
    assert second > 50


def test_pdf_chunk_after_page_break_uses_absolute_offset() -> None:
    ex, _blocks, chunks = _chain("sample.pdf", max_chars=60, overlap=0)
    page2_start = ex.locator.page_starts[1]

    page2 = [c for c in chunks if c.page == 2]
    assert page2, "样例第 2 页有正文，必须切出至少一片"
    # 专抓"逐页各自算偏移"：那样这里会是 0 或很小的数
    assert page2[0].char_start >= page2_start
    assert page2[0].page == 2


def test_pdf_page_of() -> None:
    loc = Locator("pdf", (0, 100, 250))
    assert loc.page_of(0) == 1
    assert loc.page_of(99) == 1
    assert loc.page_of(100) == 2
    assert loc.page_of(260) == 3
    assert Locator("text").page_of(5) is None


def test_pdf_without_text_layer_says_scanned() -> None:
    from pypdf import PdfWriter

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)

    with pytest.raises(EmptyDocument) as err:
        extract_text(buf.getvalue(), "scan.pdf")
    # 不能只说"文件为空"——用户会以为文件坏了，实际是图片
    assert "扫描件" in str(err.value)


def test_encrypted_pdf_is_rejected() -> None:
    from pypdf import PdfReader, PdfWriter

    reader = PdfReader(str(FIXTURES / "sample.pdf"))
    writer = PdfWriter()
    for page in reader.pages:
        writer.add_page(page)
    writer.encrypt("secret")
    buf = io.BytesIO()
    writer.write(buf)

    with pytest.raises(ParseError) as err:
        extract_text(buf.getvalue(), "secret.pdf")
    assert "加密" in str(err.value)


# ---------------------------------------------------------------------------
# 真不支持的格式
# ---------------------------------------------------------------------------


def test_doc_is_still_rejected() -> None:
    with pytest.raises(UnsupportedFormat) as err:
        extract_text(b"\xd0\xcf\x11\xe0", "old.doc")
    assert "docx" in str(err.value)  # 要告诉用户怎么转


def test_unknown_suffix_is_rejected() -> None:
    with pytest.raises(UnsupportedFormat):
        extract_text(b"abc", "sheet.xlsx")


def test_broken_docx_raises_parse_error() -> None:
    # 把 .doc 改名成 .docx 是很常见的操作，不能在 zipfile 那层抛出英文异常
    with pytest.raises(ParseError):
        extract_text(b"not a zip at all", "fake.docx")


def test_truncated_pdf_raises_parse_error() -> None:
    with pytest.raises(ParseError):
        extract_text(b"%PDF-1.4 broken", "broken.pdf")
