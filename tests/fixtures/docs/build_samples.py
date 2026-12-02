"""生成三格式解析用的最小样例文件（可重复运行，覆盖同名产物）。

为什么样例要自己造，而不是找现成文件
    现成文件有两个问题：来源不可控（可能含真实业务数据）、不可复现（换台机器
    就没有）。这三份是逐个字节构造的，内容、页数、表格结构都写死在这里，
    任何人 `python tests/fixtures/docs/build_samples.py` 都能得到同样的文件。

为什么 PDF 用英文
    带中文的 PDF 必须嵌入 CID 字体，手写字体字典比写解析器还长。样例的目的是
    验证「字节 → 文本 → 偏移」这条链路，不是验证中文字体渲染；中文场景由
    DOCX 与 HTML 两份样例覆盖。真实中文 PDF 到位后再补一轮回归。

为什么 DOCX 手写 zip 而不用 python-docx
    docx 就是 zip + 几个 XML，手写能精确控制段落样式与表格结构，也不用为造
    样例多引一个运行时依赖（python-docx 会进入 pyproject）。
"""

from __future__ import annotations

import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# PDF：手写最小结构（Catalog / Pages / 两个 Page / 两个内容流 / 一个字体）
# ---------------------------------------------------------------------------


def _pdf_text_stream(lines: list[str]) -> bytes:
    """一段文字内容流。用 T* 逐行下移，行距由 TL 控制。"""
    escaped = []
    for line in lines:
        # PDF 字面量字符串里这三个字符必须转义，否则解析器会把 ) 当结束符
        escaped.append(line.replace("\\", r"\\").replace("(", r"\(").replace(")", r"\)"))
    body = ["BT", "/F1 12 Tf", "14 TL", "72 720 Td"]
    for i, line in enumerate(escaped):
        if i:
            body.append("T*")
        body.append(f"({line}) Tj")
    body.append("ET")
    return ("\n".join(body) + "\n").encode("latin-1")


def build_pdf(pages: list[list[str]]) -> bytes:
    """按 PDF 1.4 规范拼一个多页文档，xref 偏移逐个计算。"""
    n_pages = len(pages)
    # 对象编号：1=Catalog 2=Pages 3=Font，之后每页占两个（Page / Contents）
    font_no = 3
    first_page_no = 4

    page_nos = [first_page_no + 2 * i for i in range(n_pages)]
    content_nos = [n + 1 for n in page_nos]

    kids = " ".join(f"{n} 0 R" for n in page_nos)

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: dict[int, int] = {}

    def add(obj_no: int, body: str) -> None:
        offsets[obj_no] = len(out)
        out.extend(f"{obj_no} 0 obj\n{body}\nendobj\n".encode("latin-1"))

    add(1, "<< /Type /Catalog /Pages 2 0 R >>")
    add(2, f"<< /Type /Pages /Kids [{kids}] /Count {n_pages} >>")
    add(font_no, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")

    for page_no, content_no, lines in zip(page_nos, content_nos, pages):
        add(
            page_no,
            "<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 {font_no} 0 R >> >> "
            f"/Contents {content_no} 0 R >>",
        )
        stream = _pdf_text_stream(lines)
        # Length 必须写精确字节数，多一个少一个都可能让解析器读歪
        offsets[content_no] = len(out)
        out.extend(f"{content_no} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode())
        out.extend(stream)
        out.extend(b"\nendstream\nendobj\n")

    max_obj = content_nos[-1] if content_nos else font_no
    total_objs = max_obj + 1

    xref_at = len(out)
    out.extend(f"xref\n0 {total_objs}\n".encode())
    out.extend(b"0000000000 65535 f \n")
    for obj_no in range(1, total_objs):
        out.extend(f"{offsets[obj_no]:010d} 00000 n \n".encode())

    out.extend(
        f"trailer\n<< /Size {total_objs} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF\n".encode()
    )
    return bytes(out)


# ---------------------------------------------------------------------------
# DOCX：zip + 三个 XML
# ---------------------------------------------------------------------------

_CONTENT_TYPES = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
</Types>
"""

_RELS = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
</Relationships>
"""

_DOCUMENT = """<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:body>
    <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>差旅报销制度</w:t></w:r></w:p>
    <w:p><w:r><w:t>本制度适用于全体在职员工，自发布之日起执行。</w:t></w:r></w:p>
    <w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>住宿标准</w:t></w:r></w:p>
    <w:tbl>
      <w:tr>
        <w:tc><w:p><w:r><w:t>城市等级</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>每晚上限</w:t></w:r></w:p></w:tc>
      </w:tr>
      <w:tr>
        <w:tc><w:p><w:r><w:t>一线城市</w:t></w:r></w:p></w:tc>
        <w:tc><w:p><w:r><w:t>600 元</w:t></w:r></w:p></w:tc>
      </w:tr>
    </w:tbl>
    <w:p><w:pPr><w:pStyle w:val="Heading2"/></w:pPr><w:r><w:t>报销流程</w:t></w:r></w:p>
    <w:p><w:r><w:t>提交发票后五个工作日内完成审核。</w:t></w:r></w:p>
  </w:body>
</w:document>
"""


def build_docx() -> bytes:
    import io

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", _CONTENT_TYPES)
        z.writestr("_rels/.rels", _RELS)
        z.writestr("word/document.xml", _DOCUMENT)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>差旅报销制度</title>
  <style>body { color: #333; } .hidden { display: none; }</style>
  <script>var STYLE_TOKEN_1234 = "不应出现在正文里";</script>
</head>
<body>
  <h1>差旅报销制度</h1>
  <p>本制度适用于全体在职员工，自发布之日起执行。</p>
  <h2>报销范围</h2>
  <p>交通费 &amp; 住宿费，均需提供合规发票。</p>
  <ul>
    <li>市内交通</li>
    <li>城际差旅</li>
  </ul>
  <script>console.log("SCRIPT_TOKEN_5678");</script>
</body>
</html>
"""


def main() -> None:
    (HERE / "sample.pdf").write_bytes(
        build_pdf(
            [
                [
                    "Travel Reimbursement Policy",
                    "Section 1 Scope",
                    "This policy applies to all full-time employees.",
                ],
                [
                    "Section 2 Accommodation",
                    "The nightly limit is 600 CNY in tier-one cities.",
                    "Section 3 Workflow",
                    "Invoices are reviewed within five business days.",
                ],
            ]
        )
    )
    (HERE / "sample.docx").write_bytes(build_docx())
    (HERE / "sample.html").write_text(_HTML, encoding="utf-8")

    for name in ("sample.pdf", "sample.docx", "sample.html"):
        path = HERE / name
        print(f"{name:14s} {path.stat().st_size:>6} bytes")


if __name__ == "__main__":
    main()
