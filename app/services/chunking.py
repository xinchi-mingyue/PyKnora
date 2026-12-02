"""2B 切分层：把 Block 列表切成带「原文区间」的 Chunk。

================================================================================
这个文件是谁的
================================================================================
负责人：成员三（2B 文档处理与索引）
任务：M3-02 切分与位置记录（Day1 T11；TXT / MD 与三格式共用同一套切分）
依据：docs/Day02/00-波次0契约对齐.md 议题三（位置 = 字符区间 + 章节标题）
定稿：12-成员三-Day02操作步骤.md S7；11-...任务清单与完成度.md M3-02

================================================================================
一句话职责
================================================================================
输入 Block 列表 + 原文，输出 Chunk 列表。每个 Chunk 记住它在原文中的
[char_start, char_end) 区间，内容一律由区间从原文取出。
不写库、不算哈希、不判权限、不碰代次。

================================================================================
四条不可让步的约束
================================================================================
1. 切的是「区间」，不是字符串。
   content 一律取 text[char_start:char_end]，因此恒有
   text[chunk.char_start:chunk.char_end] == chunk.content。
   反过来做（先切字符串、再 find 定位）会在重复句上静默指错，而且
   「切片回原文相等」这条断言抓不出来 —— 和解析层同一个坑。

2. 切点优先落在句末，不用纯字符硬切。
   中文 。！？；… 无条件算句末；英文 . 只在「其后为空白或到结尾」时才算，
   否则「第 3.2 条」「每晚 500.00 元」会被从数字中间劈开。
   硬切只是兜底：窗口内找不到句末时才停在窗口末尾。

3. 相邻片段之间只允许重叠或空白，绝不允许丢掉非空白字符。
   下一片起点 = 本片末尾 − overlap，且被夹在 (上一片起点, 本片末尾] 之内。
   丢字不会报错，只会让那段内容检索永远查不到 —— 所以只能用覆盖率来验。
   （片首片尾会 trim 掉空行，所以区间之间可能夹着 2 个换行，那不是丢内容。）

4. 同一句出现在多处时，各自落在自己的区间里。
   这是「位置可信」的可执行证据：三处必须能被三个不同片段分别覆盖。

================================================================================
与解析层的分工（别在这里重做解析已经做的事）
================================================================================
- 标题块（kind="heading"）由切分层并入其下正文，区间从标题行首起算。
  好处：非空白字符覆盖率 100%，「住宿标准」这类标题词也能被检索命中。
  代价：content 里带 ## 和换行 —— 今天没有前端，这个代价还没到期。
- 文档首块若是 level==1 的标题且独成一组，视为「文档标题」并入紧随的第一节，
  不单独成片。否则每份文档都会多出一片 11 字的垃圾片（只有文档名）。

================================================================================
今天不做的（写进已知限制，不假装支持）
================================================================================
- 不做语义/向量切分，只做结构 + 长度
- 不跨节合并：一节的内容绝不与相邻节拼进同一片
- 不识别表格行列，| 开头的行按普通文本处理
- 不保证「片首对齐句首」，只保证重叠不超过 overlap（见下）

================================================================================
片首为什么要单独处理
================================================================================
尾片切点是回退到句末的，但**片首**由「前片末尾 − overlap」决定，那个位置
很可能落在句子中间。若强行要求片首也对齐句首，回退距离就变成「到上一个句号
的距离」，可能长达 200 字，overlap 完全失控。
所以：片首先按 前片末尾 − overlap 落位，再从该位置**向后**最多 overlap 字找
最近的句首，找到就用它（重叠变小），找不到就保持原位（片首在句中）。
结果：重叠长度在 0～overlap 之间浮动，永不超标。

================================================================================
完成判据（能跑出结果才算完成）
================================================================================
□ v1 / v2 每片 text[cs:ce] == content
□ 相邻片：start <= 上一片 end（无缝），且重叠 <= overlap
□ 每片的 section 与区间起点所在节的标题一致
□ 全文非空白字符 100% 被某个片段覆盖（含标题）
□ 同一句出现三处时，三处各自被不同片段完整覆盖
□ 尾片短于 min_chars 时并入前片（该节只有一片时除外）
"""

from __future__ import annotations

from dataclasses import dataclass

from app.services.parsing import Block

__all__ = [
    "DEFAULT_MAX_CHARS",
    "DEFAULT_MIN_CHARS",
    "DEFAULT_OVERLAP",
    "Chunk",
    "ChunkingError",
    "split",
]

DEFAULT_MAX_CHARS = 400
DEFAULT_OVERLAP = 50
DEFAULT_MIN_CHARS = 80

# 中文句末标点：这类符号本身就是句子边界，无条件认。
# 不含英文 . 和 ! ? —— 它们的歧义（小数、缩写、版本号）必须靠上下文判断。
_CN_SENTENCE_END = "。！？；…"


class ChunkingError(ValueError):
    """切分参数或输入不合法。消息是给人看的中文短句。"""


@dataclass(frozen=True)
class Chunk:
    """一个检索单元。

    char_start / char_end 是相对「传进来的这份文本」的左闭右开区间，
    恒满足 text[char_start:char_end] == content。

    对 TXT / MD，"这份文本"就是原文件内容，偏移可以直接回原文件截取。
    对 PDF / DOCX / HTML，文本是从字节提取出来的，与原文件没有线性对应关系，
    此时 source_kind="extracted"，并用 page / para / block 补一个可读位置。
    """

    chunk_no: int
    content: str
    char_start: int
    char_end: int
    section: str | None
    source_kind: str | None = None
    page: int | None = None
    para: int | None = None
    block: int | None = None

    @property
    def source_position(self) -> dict:
        """契约约定写入 indexed_chunks.source_position 的形态。

        TXT / MD 保持原样三个键 —— 新增格式才加键，老数据的形态一个字没变。
        加键是向后兼容的：消费方只读 char_start / char_end / section 时不受影响。
        """
        position: dict = {
            "char_start": self.char_start,
            "char_end": self.char_end,
            "section": self.section,
        }
        if self.source_kind is not None:
            position["source_kind"] = self.source_kind
        for key in ("page", "para", "block"):
            value = getattr(self, key)
            if value is not None:
                position[key] = value
        return position


def split(
    blocks: list[Block],
    text: str,
    *,
    max_chars: int = DEFAULT_MAX_CHARS,
    overlap: int = DEFAULT_OVERLAP,
    min_chars: int = DEFAULT_MIN_CHARS,
    position_kind: str | None = None,
    page_starts: tuple[int, ...] = (),
) -> list[Chunk]:
    """把 Block 列表切成 Chunk 列表。

    参数
        blocks: 解析层产出，按原文顺序
        text:   同一份原始文本（区间从这里取内容）
        max_chars: 单片长度上限；尾片并入后允许略超
        overlap:   相邻片目标重叠字数；实际重叠在 0～overlap 之间
        min_chars: 尾片合并阈值（按非空白字符计）
        position_kind: 文本的来源格式（extract.Locator.kind）。不给或给 "text"
                  时保持老形态（三个键），给 pdf/docx/html 时补 source_kind
                  与 page / para / block —— 这三种的偏移回不到原文件。
        page_starts: 仅 PDF 用，每页在全文中的起始偏移

    异常
        ChunkingError: 参数越界，或 block 区间越出 text
    """
    _validate(blocks, text, max_chars, overlap, min_chars)

    if not blocks:
        return []

    groups = _merge_document_title(_group_by_section(blocks))

    spans: list[tuple[int, int, str | None]] = []
    for group in groups:
        spans.extend(_section_spans(text, group, max_chars, overlap, min_chars))

    return [
        _build_chunk(no, start, end, section, blocks, position_kind, page_starts, text)
        for no, (start, end, section) in enumerate(spans, start=1)
    ]


def _build_chunk(
    no: int,
    start: int,
    end: int,
    section: str | None,
    blocks: list[Block],
    position_kind: str | None,
    page_starts: tuple[int, ...],
    text: str,
) -> Chunk:
    """按来源格式决定要不要带位置附加字段。

    只有 PDF / DOCX / HTML 需要 —— TXT / MD 的偏移本来就能回原文件截取，
    多写一个 source_kind 反而让老数据与新数据出现两种形态。
    """
    extra: dict = {}
    if position_kind and position_kind != "text":
        extra["source_kind"] = "extracted"
        block_no = _block_no_at(blocks, start)
        if position_kind == "pdf":
            page = _page_at(page_starts, start)
            if page is not None:
                extra["page"] = page
        elif position_kind == "docx":
            extra["para"] = block_no
        elif position_kind == "html":
            extra["block"] = block_no

    return Chunk(
        chunk_no=no,
        content=text[start:end],
        char_start=start,
        char_end=end,
        section=section,
        **extra,
    )


def _block_no_at(blocks: list[Block], offset: int) -> int:
    """offset 落在第几个 Block（1 起）。

    片首可能落在上一片的重叠区里，取"最后一个起点不超过 offset 的块" ——
    这样 para / block 表示的是"这段内容主要来自哪一段"，而不是"从哪一段开始"。
    """
    found = 1
    for i, b in enumerate(blocks, start=1):
        if b.char_start <= offset:
            found = i
        else:
            break
    return found


def _page_at(page_starts: tuple[int, ...], offset: int) -> int | None:
    """offset 落在第几页（1 起）。非 PDF（无 page_starts）返回 None。"""
    if not page_starts:
        return None
    page = 1
    for i, start in enumerate(page_starts, start=1):
        if offset >= start:
            page = i
        else:
            break
    return page


# ---------------------------------------------------------------------------
# 参数与输入校验
# ---------------------------------------------------------------------------


def _validate(
    blocks: list[Block], text: str, max_chars: int, overlap: int, min_chars: int
) -> None:
    if not isinstance(text, str):
        raise ChunkingError("切分入参必须是已解码的文本（str），不能直接传字节")
    if max_chars <= 0:
        raise ChunkingError("max_chars 必须大于 0")
    if overlap < 0:
        raise ChunkingError("overlap 不能为负")
    if overlap >= max_chars:
        raise ChunkingError("overlap 必须小于 max_chars，否则窗口无法前进")
    if min_chars < 0:
        raise ChunkingError("min_chars 不能为负")

    for b in blocks:
        if b.char_start < 0 or b.char_end > len(text) or b.char_start > b.char_end:
            raise ChunkingError(
                f"Block 区间越界：[{b.char_start}, {b.char_end})，文本长度 {len(text)}"
            )
        if text[b.char_start : b.char_end] != b.text:
            raise ChunkingError(
                f"Block 区间与文本不一致：[{b.char_start}, {b.char_end})"
            )


# ---------------------------------------------------------------------------
# 分组
# ---------------------------------------------------------------------------


def _group_by_section(blocks: list[Block]) -> list[list[Block]]:
    """按节分组：标题开新组，其下正文归入该组。

    以「标题块」而不是「section 变化」为主判据，是为了处理两个相邻标题
    文字相同的情况（section 值相同但确实是两节）。
    """
    groups: list[list[Block]] = []

    for b in blocks:
        if not groups:
            groups.append([b])
            continue

        current = groups[-1]
        if b.kind == "heading" or b.section != current[0].section:
            groups.append([b])
        else:
            current.append(b)

    return groups


def _merge_document_title(groups: list[list[Block]]) -> list[list[Block]]:
    """把「文档标题」并入紧随的第一节，避免多出一片纯标题碎片。

    判定严格：只在第一组恰好只有一个 level==1 的标题块，且后面还有组时生效。
    若该标题下本来就有正文，那它是真节，不合并。
    """
    if len(groups) < 2:
        return groups

    first = groups[0]
    if len(first) == 1 and first[0].kind == "heading" and first[0].level == 1:
        return [first + groups[1]] + groups[2:]

    return groups


# ---------------------------------------------------------------------------
# 一节内部的滑窗
# ---------------------------------------------------------------------------


def _section_spans(
    text: str,
    group: list[Block],
    max_chars: int,
    overlap: int,
    min_chars: int,
) -> list[tuple[int, int, str | None]]:
    """一节内滑窗，返回未编号的区间列表。"""
    # 取组内最后一个标题的 section：文档标题并入第一节后，组里有 2 个 heading，
    # 该片属于「1. 适用范围」而不是「差旅报销制度 v1」。
    section = _group_section(group)
    section_start = group[0].char_start
    section_end = group[-1].char_end

    if section_end <= section_start:
        return []

    spans: list[list[int]] = []
    pos = section_start

    while pos < section_end:
        window_end = min(pos + max_chars, section_end)
        cut = _cut_point(text, pos, window_end, section_end)
        spans.append([pos, cut])

        if cut >= section_end:
            break

        # 下一片起点：回退 overlap，再向后对齐到句首（只在 overlap 距离内找）
        next_start = cut - overlap
        if next_start <= pos:
            next_start = pos + 1
        next_start = _align_to_sentence_start(text, next_start, cut)
        pos = next_start

    _merge_short_tail(text, spans, min_chars)

    return [(_trim_start(text, s, e), _trim_end(text, s, e), section) for s, e in spans]


def _group_section(group: list[Block]) -> str | None:
    """组归属的节名 = 组内最后一个标题的 section。

    普通组只有一个标题；「文档标题 + 第一节」合并后有两个，取后者才是
    这片真正所属的节。
    """
    headings = [b for b in group if b.kind == "heading"]
    if headings:
        return headings[-1].section
    return group[0].section


def _cut_point(text: str, start: int, window_end: int, section_end: int) -> int:
    """确定本片的右边界（不含）。

    window_end >= section_end 时直接收在节末；否则从窗口末尾往回找句末，
    找不到就停窗口末尾（硬切兜底，会切词，但保证窗口不无限延长）。
    """
    if window_end >= section_end:
        return section_end

    floor = start + 1  # 至少切出 1 个字符，保证循环前进
    i = window_end - 1

    while i >= floor:
        if _ends_sentence(text, i):
            return i + 1
        i -= 1

    return window_end


def _ends_sentence(text: str, index: int) -> bool:
    """text[index] 是否构成一个句末。"""
    ch = text[index]

    if ch in _CN_SENTENCE_END:
        return True

    # 英文句点：只有「后面是空白或已到结尾」才算句末，
    # 这样 3.2 / 500.00 / v1.2 不会被劈开。
    if ch == ".":
        nxt = text[index + 1] if index + 1 < len(text) else ""
        return nxt == "" or nxt.isspace()

    return False


def _align_to_sentence_start(text: str, pos: int, upper: int) -> int:
    """从 pos 向后找最近的句首；找不到就保持原位。

    上限是 upper（前一片末尾），因此最多把重叠吃到 0，绝不会留缝。
    """
    if _is_sentence_start(text, pos):
        return pos

    # 上限是 upper（前一片末尾）：最多把重叠吃到 0，绝不会留缝。
    for i in range(pos + 1, upper):
        if _is_sentence_start(text, i):
            return i

    return pos


def _is_sentence_start(text: str, pos: int) -> bool:
    if pos <= 0:
        return True
    return _ends_sentence(text, pos - 1)


def _merge_short_tail(text: str, spans: list[list[int]], min_chars: int) -> None:
    """尾片过短则并入前一片。

    只处理「同一节内还有前一片」的情况：天然短节（整节就一句）不动，
    否则会把唯一的片段并没了。
    """
    if len(spans) < 2:
        return

    start, end = spans[-1]
    if _visible_len(text[start:end]) >= min_chars:
        return

    spans[-2][1] = end
    spans.pop()


# ---------------------------------------------------------------------------
# 边界修剪（不改变恒等关系，只让 content 不以空白开头/结尾）
# ---------------------------------------------------------------------------


def _trim_start(text: str, start: int, end: int) -> int:
    while start < end and text[start].isspace():
        start += 1
    return start


def _trim_end(text: str, start: int, end: int) -> int:
    while end > start and text[end - 1].isspace():
        end -= 1
    return end


def _visible_len(s: str) -> int:
    """非空白字符数。中文文档里这就是「字数」的直觉含义。"""
    return sum(1 for ch in s if not ch.isspace())
