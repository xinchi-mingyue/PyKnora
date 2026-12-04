"""2B 解析层：把一段纯文本切成带「原文偏移」的 Block。

================================================================================
这个文件是谁的
================================================================================
负责人：成员三（2B 文档处理与索引）
任务：M3-01 解析（Day1 T10 的前半；今天支持 TXT / MD，另三格式由 extract.py 先提取）
依据：docs/Day02/00-波次0契约对齐.md 议题三（位置 = 字符区间 + 章节标题）
定稿：12-成员三-Day02操作步骤.md S5～S6、11-...任务清单与完成度.md M3-01

================================================================================
一句话职责
================================================================================
输入一段纯文本 + 文件名，输出 Block 列表；每个 Block 记住它在「原文」中的
[char_start, char_end) 区间。不切分、不算哈希、不读文件字节、不碰数据库。

================================================================================
四条不可让步的约束（每条都对应一个会静默出错的坑）
================================================================================
1. 偏移一律用游标累加「算」出来，禁止用 text.find(block_text) 事后回填。
   制度文档里「员工出差住宿上限为每晚」这类句子会重复出现，find() 永远返回
   第一处 —— 第三段被指到第一段，且不报任何错。更麻烦的是
   text[cs:ce] == block.text 这个断言在 find 回填时恒成立，抓不出这个错。
   所以验证必须额外断言「同一句出现三处时，三个 char_start 互不相同」。

2. 位置相对「原始解码文本」，不相对规范化文本。
   normalize() 只服务内容哈希，绝不参与位置计算。这样用户拿原文件按位置
   截取能精确对上，引用才叫可核实。

3. block.text 一律取原文切片 text[char_start:char_end]，不重新拼接。
   因此单行段落的 text 天然不含行尾 \\r（\\r 落在 char_end 之外）；
   多行段落内部的 \\r\\n 会原样保留 —— 这是保恒等的代价，不是 bug。
   要干净的 content 由切分层（M3-02）决定，解析层不替它做归一。

4. 标题也产出一个 Block（kind="heading"），它的 text 含 # 前缀，
   而 section 存清洗后的标题文本（去掉 # 与前导空格）。
   切分阶段把标题并入其下正文，这样覆盖率能到 100%、标题词也能被检索命中。

================================================================================
今天不做的（写进已知限制，不假装支持）
================================================================================
- PDF / DOCX / HTML：本层不碰字节，由 app/services/extract.py 先提取成文本再进来。
  所以本层收不到"文件"，只收"已经解好的字符串"。.doc / .rtf / .odt / .xlsx 仍拒绝
- 围栏代码块（三个反引号）：不识别，块内以 # 开头的行会被误判为标题
- 表格结构（| 开头）：当普通段落，不解析行列
- 位置只相对"传进来的这份文本"：PDF/DOCX 提取后的文本与原文件字节没有线性
  关系，能否按原文件截取由 extract.Locator.kind 说明，本层不做判断

================================================================================
完成判据（能跑出结果才算完成）
================================================================================
□ travel_policy_v1.md / v2.md 均能解析，且每块 text[cs:ce] == block.text
□ 相邻块不重叠、不倒退；末块 char_end <= len(text)
□ 同一句出现三处时，三处 char_start 互异且各自切回自己的原文
□ CRLF 文本：单行段落 text 不含 \\r；多行段落内部保留（恒等优先）
□ BOM 开头：首块 char_start == 1（BOM 不算正文），且切片仍能对上
□ 空文本 / 纯空白 → EmptyDocument；.doc → UnsupportedFormat（.pdf/.docx/.html 已放行）
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "Block",
    "EmptyDocument",
    "ParseError",
    "UnsupportedFormat",
    "parse_text",
]

_BOM = "\ufeff"

# 只用于「判断某一行是不是标题」，不用于定位。
# 绝对位置由游标给出，正则给出的只是行内匹配结果 —— 这两件事不能混。
_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(\S.*)$")

# 明确不支持的格式，命中就报错，不假装能解析成文本。
# PDF / DOCX / HTML 已由 app/services/extract.py 先提取成文本，到这里时
# 入参本来就是字符串，所以放行；.doc 是老二进制格式，提取层也读不了。
_UNSUPPORTED = {".doc", ".rtf", ".odt", ".xlsx"}


class ParseError(ValueError):
    """解析失败的基类。

    消息是给人看的中文短句，不做堆栈透出——worker 兜底捕获后原样写到两处：
    `ingestion_jobs.error_message`（`GET /jobs/{id}` 会直接回给前端）与
    `document_versions.failure_reason`。所以这里写"文件可能已损坏"这种人话，
    而不是 `ValueError: invalid literal` 那种。

    继承关系本身还决定错误码：`ingestion_service.error_code_for()` 按**类型**
    映射 `ingestion_jobs.error_code` —— 本类 → `corrupted_file`，
    `UnsupportedFormat` → `unsupported_format`，`EmptyDocument` → `empty_content`。
    新增子类必须同步补那条映射，否则会落到兜底的 `indexing_failed`。
    """


class EmptyDocument(ParseError):
    """文本为空或只有空白，没有任何可索引内容。"""


class UnsupportedFormat(ParseError):
    """不支持的格式（.doc / .rtf / .odt / .xlsx）。

    PDF / DOCX / HTML 已支持，走 extract.py 提取；这三类不再抛本异常。
    """


@dataclass(frozen=True)
class Block:
    """原文的一个语义块。

    char_start / char_end 是相对「原始解码文本」的左闭右开区间，
    恒满足 text[char_start:char_end] == text。
    """

    text: str
    char_start: int
    char_end: int
    section: str | None
    kind: str
    level: int = 0


def parse_text(text: str, filename: str = "") -> list[Block]:
    """把纯文本切成 Block 列表。

    参数
        text: 已经解码好的文本（不是字节）
        filename: 用于判断格式；无扩展名按 TXT 处理

    异常
        UnsupportedFormat: 命中 .doc / .rtf / .odt / .xlsx
        EmptyDocument: 切完一个块都没有
    """
    _reject_unsupported(filename)

    if not isinstance(text, str):
        raise ParseError("解析入参必须是已解码的文本（str），不能直接传字节")

    blocks = _scan(text)
    if not blocks:
        raise EmptyDocument("文件为空，没有可解析的文本")
    return blocks


def _reject_unsupported(filename: str) -> None:
    suffix = Path(filename).suffix.lower() if filename else ""
    if suffix not in _UNSUPPORTED:
        return
    if suffix == ".doc":
        raise UnsupportedFormat(
            "暂不支持 .doc（Word 97-2003 二进制格式），请另存为 .docx 再导入"
        )
    raise UnsupportedFormat(f"暂不支持解析 {suffix} 文件")


def _scan(text: str) -> list[Block]:
    """逐行扫描 + 游标累加。这是本文件唯一计算偏移的地方。"""
    blocks: list[Block] = []
    section: str | None = None

    para_start: int | None = None
    para_end: int = 0

    def flush_paragraph() -> None:
        """把累积中的段落落成一个 Block。"""
        nonlocal para_start, para_end

        if para_start is None:
            return

        blocks.append(
            Block(
                text=text[para_start:para_end],
                char_start=para_start,
                char_end=para_end,
                section=section,
                kind="paragraph",
                level=0,
            )
        )
        para_start = None

    cursor = 0

    # 只按 \n 切分，不用 str.splitlines()：
    # splitlines() 会在 \v、\f、\x1c-\x1e、\u2028 处也切，行号语义会乱，
    # 而这里需要的是「物理换行」一个含义。
    for line_no, raw in enumerate(text.split("\n")):
        # 行尾 \r 不算内容：它落在 char_end 之外，所以单行段落的 text 不带它
        content = raw.removesuffix("\r")

        line_start = cursor

        # 原文开头的 BOM 不是正文：跳过它，但不吞掉它的位置
        if line_no == 0 and content.startswith(_BOM):
            content = content[len(_BOM) :]
            line_start += len(_BOM)

        line_end = line_start + len(content)

        if not content.strip():
            flush_paragraph()
        else:
            matched = _HEADING.match(content)
            if matched:
                # 标题开启新的一节：先收口上一段，再落标题块
                flush_paragraph()
                section = matched.group(2).strip()
                blocks.append(
                    Block(
                        text=content,
                        char_start=line_start,
                        char_end=line_end,
                        section=section,
                        kind="heading",
                        level=len(matched.group(1)),
                    )
                )
            else:
                # 非空正文行：连续多行合并成一段
                if para_start is None:
                    para_start = line_start
                para_end = line_end

        # 游标前进：本行原始长度 + 那个 \n
        cursor += len(raw) + 1

    flush_paragraph()
    return blocks
