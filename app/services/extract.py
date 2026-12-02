"""2B 提取层：把文件字节变成「可解析的纯文本 + 定位信息」。

================================================================================
这个文件是谁的
================================================================================
负责人：成员三（2B · 文档处理与索引）
任务：M3-01 解析的前半段 / T10 第③块（PDF / DOCX / HTML）
方案：docs/Day02/10-三格式解析实现方案.md
契约：docs/Day02/00-波次0契约对齐.md §D3（导入只收文本 → 本层今天不接路由）

================================================================================
一句话职责
================================================================================
bytes + filename → Extracted(text, locator)。不切块、不算哈希、不碰数据库。
字节是唯一的入口，字符串是唯一的出口。

================================================================================
为什么单独一层，而不是把字节塞进 parse_text
================================================================================
parse_text 的不变式是 text[char_start:char_end] == block.text，它只认字符串。
"字节怎么变成文本"是另一件事：将来加 OCR、加 .doc 转换，只换本文件，
parse_text 与 chunking 一行不用动。

反过来做（改 parse_text 签名为收 bytes）要动 22 个调用点，其中 20 个传的
本来就是内存里的字符串，为了两个新格式让它们全部改签名，不划算。

================================================================================
位置语义：本层产出的偏移**不是**原文件位置
================================================================================
char_start / char_end 相对「本层产出的这份文本」，不是相对 .pdf / .docx 文件。
PDF 的字节和文本没有线性关系（压缩流 + 字体子集），DOCX 更彻底（zip 压缩后
字节位置无意义）。所以：
- TXT / MD：文本就是文件内容，可按原文件截取 → Locator.kind == "text"
- 其余三种：只能取回同一段文字，不能按原文件截取 → kind 记录实际格式，
  split() 据此给 source_position 补 source_kind="extracted" 与页/段号。

================================================================================
三种格式各自最容易被写错的一处
================================================================================
1. PDF 必须**先拼成全文再交给 parse_text**。逐页各自算偏移的话，第 3 页首段的
   char_start 是页内偏移（比如 12），下游拿它去切全文会切到第 1 页的内容，
   而且不报错。页号不是逐页记的，是由「累计偏移」反查出来的。
2. DOCX 不能一把 root.iter("w:p")。那样顺序对，但表格里两列的段落会挨在一起，
   "住宿标准"与"一线城市"粘成一句，检索命中率下降且没人看得出来。
   必须递归 w:body，遇到 w:tbl 按 w:tr → w:tc 走，格与格之间留空行。
3. HTML 必须跳过 script / style。不跳的话，检索会命中一堆 JS 变量名，
   而且这些命中看上去"有出处"（指向正文某段），比搜不到更糟。

================================================================================
标题怎么跨格式统一（否则 section 链路断掉）
================================================================================
parse_text 只认 Markdown 的 `#`。DOCX 的标题是 pStyle="Heading2"，HTML 是 <h2>，
两者都不带 `#`。若原样输出，所有段落 section 都是 None，切分不再按节分组，
整篇文档会变成一整片。
所以本层把两者都转成 `#` 前缀（`## 住宿标准`），让 parse_text 用同一套规则识别。
这是刻意的"改写原文"，代价是 char 偏移相对改写后的文本 —— 与上面"extracted"
的声明一致，不矛盾。

================================================================================
今天不做的（写进已知限制）
================================================================================
- 不做 OCR：扫描件 PDF 提取为空，抛 EmptyDocument 并说明"可能是扫描件"
- 不还原 PDF 表格：列序会串行，无法可靠还原
- 不去重页眉页脚：多页 PDF 每页重复，宁可重复也不误删正文
- 不抽 DOCX 页眉 / 脚注 / 批注：不在 word/document.xml 里
- 不支持 .doc（Word 97-2003 二进制）、.rtf、.odt
- 不处理 PDF 的阅读顺序错乱（双栏排版会串行）
"""

from __future__ import annotations

import codecs
import io
import re
import zipfile
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from xml.etree import ElementTree as ET

from app.services.parsing import EmptyDocument, ParseError, UnsupportedFormat

__all__ = ["Extracted", "Locator", "extract_text"]

# PDF 页间分隔符。用换页符而不是纯换行，是为了让"这是第几页"可以被反查：
# 拼的时候记下每页起点，之后任意 char_start 落进哪个区间就是哪一页。
_PAGE_SEP = "\n\f\n"

_DOCX_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

# 只认 Heading 1..9；Word 的 "标题 1" 本地化名称在 XML 里仍是 Heading1
_HEADING_STYLE = re.compile(r"^[Hh]eading\s*([1-9])$")


@dataclass(frozen=True)
class Locator:
    """这份文本是怎么来的，以及怎么把偏移映射回可读位置。

    kind 取值
        text  源文件本身是文本（TXT / MD），偏移可按原文件截取
        pdf   逐页提取后拼接，page_starts 记录每页起点
        docx  按 w:p 与 w:tc 展开
        html  剥标签后展开
    """

    kind: str
    page_starts: tuple[int, ...] = ()

    def page_of(self, offset: int) -> int | None:
        """返回 offset 所在的页码（1 起）；非 PDF 返回 None。"""
        if not self.page_starts:
            return None
        page = 1
        for i, start in enumerate(self.page_starts, start=1):
            if offset >= start:
                page = i
            else:
                break
        return page


@dataclass(frozen=True)
class Extracted:
    """提取结果：文本 + 定位方式。分开给，是因为调用方可能只用文本。"""

    text: str
    locator: Locator


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def extract_text(data: bytes, filename: str = "") -> Extracted:
    """把文件字节提取成纯文本。

    参数
        data: 文件原始字节。传 str 会报错 —— 这里只收字节，不接受"已经解好的文本"，
              否则调用方会在 PDF 上先 decode 一次，得到乱码还不知道错在哪。
        filename: 靠扩展名判断格式；无扩展名按纯文本处理

    异常
        UnsupportedFormat: .doc / .rtf / .odt / .xlsx 等
        EmptyDocument:    提取结果为空（扫描件 PDF 会带上专门的提示）
        ParseError:       加密、结构损坏、编码全部探测失败
    """
    if not isinstance(data, (bytes, bytearray)):
        raise ParseError("extract_text 只接收字节，请传入文件原始内容（bytes）")

    data = bytes(data)
    suffix = Path(filename).suffix.lower() if filename else ""

    if suffix in ("", ".txt", ".md", ".markdown"):
        return Extracted(_decode_text(data), Locator("text"))
    if suffix in (".html", ".htm"):
        return Extracted(_extract_html(data), Locator("html"))
    if suffix == ".docx":
        return Extracted(_extract_docx(data), Locator("docx"))
    if suffix == ".pdf":
        text, starts = _extract_pdf(data)
        return Extracted(text, Locator("pdf", starts))

    if suffix == ".doc":
        raise UnsupportedFormat(
            "暂不支持 .doc（Word 97-2003 二进制格式），请另存为 .docx 再导入"
        )
    raise UnsupportedFormat(
        f"暂不支持解析 {suffix or '无扩展名文件'}，"
        "当前支持 TXT / MD / PDF / DOCX / HTML"
    )


# ---------------------------------------------------------------------------
# 纯文本：编码探测
# ---------------------------------------------------------------------------


def _decode_text(data: bytes) -> str:
    """BOM 优先 → UTF-8 → GB18030。

    顺序不能反。先试 GB18030 的话，几乎任何字节序列都能"解成功"（它的编码空间
    覆盖了绝大多数双字节组合），UTF-8 文件会被解成乱码且不报错 —— 乱码进索引，
    检索永远命中不了，还查不出原因。
    """
    if data.startswith(codecs.BOM_UTF8):
        return data.decode("utf-8-sig")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16")

    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        pass

    try:
        return data.decode("gb18030")
    except UnicodeDecodeError as exc:
        raise ParseError("文件编码无法识别（已尝试 UTF-8 与 GB18030）") from exc


# ---------------------------------------------------------------------------
# HTML
# ---------------------------------------------------------------------------

_HTML_SKIP = {"script", "style", "head"}
_HTML_BLOCK = {
    "p", "div", "br", "li", "tr", "td", "th", "section", "article",
    "table", "ul", "ol", "pre", "blockquote", "hr", "body", "html",
}
_HTML_HEADING = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}


class _HTMLText(HTMLParser):
    """剥标签取正文。

    convert_charrefs=True（默认）会把 &amp; / &nbsp; 解码成字符，
    否则正文里会残留字面量 "&amp;"，检索 "A&B" 永远命中不到。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip_depth = 0
        self._heading = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in _HTML_SKIP:
            self._skip_depth += 1
            return
        if tag in _HTML_BLOCK:
            self.parts.append("\n")
        if tag in _HTML_HEADING:
            self._heading = _HTML_HEADING[tag]

    def handle_endtag(self, tag: str) -> None:
        if tag in _HTML_SKIP:
            if self._skip_depth:
                self._skip_depth -= 1
            return
        if tag in _HTML_BLOCK or tag in _HTML_HEADING:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth:
            return
        if self._heading:
            # 只有标题的第一个文本片段带 #，后续嵌套 span 的文本原样拼上
            data = "#" * self._heading + " " + data.strip()
            self._heading = 0
        self.parts.append(data)


def _extract_html(data: bytes) -> str:
    charset = _sniff_html_charset(data)
    try:
        html = data.decode(charset)
    except (UnicodeDecodeError, LookupError):
        html = _decode_text(data)

    parser = _HTMLText()
    try:
        parser.feed(html)
        parser.close()
    except Exception as exc:  # noqa: BLE001 —— 结构损坏统一转成可读中文
        raise ParseError(f"HTML 结构解析失败：{type(exc).__name__}") from exc

    text = _tidy("".join(parser.parts), strip_lines=True)
    _ensure_not_empty(text, "HTML")
    return text


def _sniff_html_charset(data: bytes) -> str:
    """从 <meta charset> 里取编码；取不到按 UTF-8 试。

    只扫前 2KB：meta 声明必须在文件开头附近，扫全文会浪费，且可能命中正文里的
    一段示例代码（<pre> 里贴了个 HTML 示例）。
    """
    head = data[:2048].decode("ascii", errors="ignore").lower()
    matched = re.search(r'charset\s*=\s*["\']?([a-z0-9_\-]+)', head)
    if matched:
        name = matched.group(1)
        if name in ("gb2312", "gbk"):
            return "gb18030"
        if name in ("utf-8", "utf8"):
            return "utf-8"
    return "utf-8"


# ---------------------------------------------------------------------------
# DOCX
# ---------------------------------------------------------------------------


def _extract_docx(data: bytes) -> str:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            payload = archive.read("word/document.xml")
    except KeyError as exc:
        # zip 能打开但不是 docx（比如把 .doc 改了扩展名）
        raise ParseError("这个 .docx 里没有 word/document.xml，可能不是有效的 Word 文件") from exc
    except zipfile.BadZipFile as exc:
        raise ParseError("这个 .docx 无法作为 zip 打开，文件可能已损坏") from exc

    try:
        root = ET.fromstring(payload)
    except ET.ParseError as exc:
        raise ParseError("这个 .docx 的 document.xml 不是合法 XML") from exc

    body = root.find(f"{_DOCX_NS}body")
    if body is None:
        raise ParseError("这个 .docx 里找不到 w:body")

    out: list[str] = []
    _walk_docx_body(body, out)
    text = _tidy("".join(out), strip_lines=True)
    _ensure_not_empty(text, "DOCX")
    return text


def _walk_docx_body(container, out: list[str]) -> None:
    """按文档顺序递归：段落自成一段，表格按行/格展开。

    不用 iter()：iter 会把表格里的 w:p 也一起吐出来，顺序对，但格与格的边界
    丢了 —— 两列的文字会挨在一起变成一句话。
    """
    for child in _children(container):
        tag = child.tag
        if tag == f"{_DOCX_NS}p":
            out.append(_docx_paragraph(child))
            out.append("\n\n")
        elif tag == f"{_DOCX_NS}tbl":
            for row in child.findall(f"{_DOCX_NS}tr"):
                for cell in row.findall(f"{_DOCX_NS}tc"):
                    for para in cell.findall(f"{_DOCX_NS}p"):
                        out.append(_docx_paragraph(para))
                        out.append("\n\n")
        elif tag in (f"{_DOCX_NS}sdt", f"{_DOCX_NS}sdtContent"):
            # 内容控件（文本框等）：往里走一层，否则里面的正文全丢
            _walk_docx_body(child, out)


def _children(element):
    """只取元素子节点；跳过注释 / 处理指令等非元素节点。"""
    return [c for c in element if isinstance(c.tag, str)]


def _docx_paragraph(para) -> str:
    """一个 w:p 的文本；标题样式转成 `#` 前缀，让 parse_text 能识别。"""
    level = 0
    style = para.find(f"{_DOCX_NS}pPr/{_DOCX_NS}pStyle")
    if style is not None:
        matched = _HEADING_STYLE.match(style.get(f"{_DOCX_NS}val", "") or "")
        if matched:
            level = int(matched.group(1))

    pieces: list[str] = []
    for node in para.iter():
        if node.tag == f"{_DOCX_NS}t":
            pieces.append(node.text or "")
        elif node.tag == f"{_DOCX_NS}tab":
            pieces.append("\t")
        elif node.tag == f"{_DOCX_NS}br":
            pieces.append("\n")

    body = "".join(pieces).strip()
    if level and body:
        return "#" * level + " " + body
    return body


# ---------------------------------------------------------------------------
# PDF
# ---------------------------------------------------------------------------


def _extract_pdf(data: bytes) -> tuple[str, tuple[int, ...]]:
    try:
        from pypdf import PdfReader
    except ImportError as exc:  # pragma: no cover —— 依赖由 pyproject 保证
        raise ParseError("缺少 pypdf，无法解析 PDF：先执行 uv sync") from exc

    try:
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            # 很多 PDF 只有"权限密码"（禁止编辑），空密码就能解；
            # 解不开才是真的需要用户输密码。
            if not reader.decrypt(""):
                raise ParseError("PDF 已加密，请先解除密码后再导入")
        pages = reader.pages
    except ParseError:
        raise
    except Exception as exc:  # noqa: BLE001 —— 不把 pypdf 的英文堆栈透给用户
        raise ParseError(f"PDF 无法解析：{type(exc).__name__}") from exc

    pieces: list[str] = []
    starts: list[int] = []
    cursor = 0
    for page in pages:
        starts.append(cursor)
        try:
            raw = page.extract_text() or ""
        except Exception as exc:  # noqa: BLE001 —— 单页坏了不拖垮整份
            raise ParseError(f"PDF 第 {len(starts)} 页无法提取文字") from exc
        piece = _tidy(raw, strip_lines=True)
        pieces.append(piece)
        cursor += len(piece) + len(_PAGE_SEP)

    text = _PAGE_SEP.join(pieces)

    if not text.strip():
        raise EmptyDocument(
            "PDF 中没有可提取的文字，可能是扫描件（需要 OCR），"
            "或整份文件都是图片"
        )
    return text, tuple(starts)


# ---------------------------------------------------------------------------
# 收尾
# ---------------------------------------------------------------------------


def _tidy(text: str, *, strip_lines: bool = False) -> str:
    """统一换行、去空白、压缩过多空行。

    只做"不改变语义"的整理：中文段落内的空格一律保留，全角半角不转换。
    连续 3 个以上换行压成 2 个 —— 空白不参与切分，但留着会让偏移表虚胖。

    strip_lines
        TXT / MD 传 False：行首缩进可能是 Markdown 的代码块语义，不能动。
        PDF / DOCX / HTML 传 True：这三种的缩进是排版留白（HTML 源码的
        标签缩进、PDF 的段落缩进），留着会让每段文本带一串无意义前导空格，
        标题行变成 "  # 住宿标准" 这种形态。
    """
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    if strip_lines:
        text = "\n".join(line.strip() for line in lines)
    else:
        text = "\n".join(line.rstrip() for line in lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip("\n")


def _ensure_not_empty(text: str, what: str) -> None:
    if not text.strip():
        raise EmptyDocument(f"{what} 里没有可提取的文本")
