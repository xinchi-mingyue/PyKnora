"""M3-01 解析层测试。

归属：成员三。只测 app/services/parsing.py，不碰别人的夹具与接口。
数据：三份 fixtures 原文 + 测试内合成文本（不新建 fixture 文件，避免占用
      tests/fixtures/ 与成员四的产出撞车）。

断言分两类，缺一不可：
  ① 恒等类 —— 每块 text[cs:ce] == block.text
  ② 定位类 —— 同一句出现三处时，三处 char_start 互不相同
只有 ① 是抓不出错的：如果实现里用 text.find() 回填偏移，① 会恒成立，
而 ③ 那样「三处各指自己」的断言才会暴露问题。
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from app.services.parsing import (
    Block,
    EmptyDocument,
    ParseError,
    UnsupportedFormat,
    parse_text,
)

FIXTURES = Path(__file__).parent / "fixtures"


def _read(rel: str) -> str:
    return (FIXTURES / rel).read_text(encoding="utf-8")


def _assert_identity(text: str, blocks: list[Block]) -> None:
    """每个 Block 的 text 必须等于原文对应切片。"""
    for b in blocks:
        assert text[b.char_start : b.char_end] == b.text, (
            f"偏移与文本不一致：[{b.char_start}, {b.char_end}) -> {b.text!r}"
        )


def _assert_ordered(text: str, blocks: list[Block]) -> None:
    """块之间不重叠、不倒退，且末块不越界。"""
    for prev, cur in itertools.pairwise(blocks):
        assert prev.char_end <= cur.char_start, f"块重叠或倒退：{prev} / {cur}"
    assert blocks[-1].char_end <= len(text)


# ---------------------------------------------------------------------------
# 一、真实 fixtures 的结构
# ---------------------------------------------------------------------------


def test_v1_structure() -> None:
    text = _read("workspace-a/travel_policy_v1.md")
    blocks = parse_text(text, "travel_policy_v1.md")

    # 1 个一级标题 + 4 个二级标题 + 4 段正文 = 9（末尾空行不产块）
    assert len(blocks) == 9
    assert [b.kind for b in blocks] == [
        "heading",
        "heading",
        "paragraph",
        "heading",
        "paragraph",
        "heading",
        "paragraph",
        "heading",
        "paragraph",
    ]
    assert blocks[0].level == 1
    assert blocks[1].level == 2

    _assert_identity(text, blocks)
    _assert_ordered(text, blocks)


def test_v1_section_is_cleaned_heading() -> None:
    text = _read("workspace-a/travel_policy_v1.md")
    blocks = parse_text(text, "travel_policy_v1.md")

    # section 是清洗后的标题文本：去掉 # 与前导空格，可直接展示给用户
    assert blocks[1].section == "1. 适用范围"
    assert blocks[3].section == "2. 住宿标准"
    # 而标题块自己的 text 仍是原文切片，含 # 前缀
    assert blocks[3].text.startswith("## ")

    # 正文段落的 section 指向它所属的那一节
    lodging = [b for b in blocks if b.kind == "paragraph" and "500" in b.text]
    assert len(lodging) == 1
    assert lodging[0].section == "2. 住宿标准"


def test_v2_has_one_more_section() -> None:
    text = _read("workspace-a/travel_policy_v2.md")
    blocks = parse_text(text, "travel_policy_v2.md")

    # v2 比 v1 多「5. 变更说明」一节 = 1 标题 + 1 正文
    assert len(blocks) == 11
    assert blocks[-2].section == "5. 变更说明"
    assert "600" in blocks[-1].text

    _assert_identity(text, blocks)
    _assert_ordered(text, blocks)


def test_finance_secret_blocks() -> None:
    text = _read("workspace-b/finance_secret.md")
    blocks = parse_text(text, "finance_secret.md")

    # 1 个一级标题 + 3 段正文（含「B工作区保密制度正文」标记段）
    assert len(blocks) == 4
    merged = "\n".join(b.text for b in blocks)
    assert "B工作区保密制度正文" in merged

    _assert_identity(text, blocks)


# ---------------------------------------------------------------------------
# 二、定位正确性（这一节才是真正的防线）
# ---------------------------------------------------------------------------


def test_repeated_sentence_gets_distinct_offsets() -> None:
    """同一句出现三处，三处偏移必须互不相同。

    这是唯一能抓出「用 str.find() 回填偏移」的断言：
    find() 会三次都返回第一处的位置，恒等断言（①类）照样通过。
    """
    sentence = "员工出差住宿上限为每晚 500 元。"
    text = (
        "## 一、总则\n" + sentence + "\n\n"
        "## 二、细则\n其他无关内容。\n\n"
        "## 三、附则\n" + sentence + "\n\n"
        "## 四、过渡\n" + sentence + "\n"
    )

    blocks = parse_text(text, "repeated.md")
    hits = [b for b in blocks if b.text == sentence]

    assert len(hits) == 3
    offsets = [b.char_start for b in hits]
    assert len(set(offsets)) == 3, f"三处指向了同一位置：{offsets}"

    # 每处都要能切回自己那段原文
    for b in hits:
        assert text[b.char_start : b.char_end] == sentence

    # 对照：find() 只会给出一个位置 —— 这就是它不可用的原因
    assert text.find(sentence) == offsets[0]
    assert text.find(sentence) != offsets[1]


def test_multiline_paragraph_is_merged() -> None:
    """折行的条款要合成一个 Block，不能按行切碎。"""
    text = "# 标题\n第一行内容，\n第二行接着写，\n第三行收尾。\n"
    blocks = parse_text(text, "fold.md")

    paragraphs = [b for b in blocks if b.kind == "paragraph"]
    assert len(paragraphs) == 1
    assert paragraphs[0].text == "第一行内容，\n第二行接着写，\n第三行收尾。"
    _assert_identity(text, blocks)


def test_crlf_single_line_paragraph_has_no_cr() -> None:
    """CRLF 文件：单行段落的 text 不含行尾 \\r（\\r 落在 char_end 之外）。"""
    text = "# 标题\r\n正文只有一行。\r\n"
    blocks = parse_text(text, "crlf.md")

    para = [b for b in blocks if b.kind == "paragraph"]
    assert len(para) == 1
    assert para[0].text == "正文只有一行。"
    assert "\r" not in para[0].text
    _assert_identity(text, blocks)


def test_crlf_multiline_paragraph_keeps_inner_cr() -> None:
    """多行段落内部的 \\r\\n 会保留 —— 这是保「恒等」的代价，如实记录。"""
    text = "# 标题\r\n第一行\r\n第二行\r\n"
    blocks = parse_text(text, "crlf_multi.md")

    para = [b for b in blocks if b.kind == "paragraph"]
    assert len(para) == 1
    assert "\r\n" in para[0].text
    _assert_identity(text, blocks)


def test_bom_is_skipped_but_position_kept() -> None:
    """BOM 不是正文：首块从 1 开始，但仍相对原文，切片照样对得上。"""
    text = "\ufeff# 标题\n正文\n"
    blocks = parse_text(text, "bom.md")

    assert blocks[0].char_start == 1
    assert blocks[0].text == "# 标题"
    assert "\ufeff" not in blocks[0].text
    _assert_identity(text, blocks)


# ---------------------------------------------------------------------------
# 三、失败面
# ---------------------------------------------------------------------------


def test_empty_text_raises() -> None:
    with pytest.raises(EmptyDocument) as err:
        parse_text("", "a.txt")
    # 消息要能直接给用户看，不能是堆栈
    assert "空" in str(err.value)


def test_whitespace_only_raises() -> None:
    with pytest.raises(EmptyDocument):
        parse_text("\n\n   \n\t\n", "a.txt")


def test_unsupported_format_raises() -> None:
    # .doc 是 Word 97-2003 二进制，extract.py 也读不了，仍然拒绝
    with pytest.raises(UnsupportedFormat) as err:
        parse_text("whatever", "a.doc")
    assert ".doc" in str(err.value)
    assert "docx" in str(err.value)  # 要告诉用户怎么办，不能只说"不支持"


def test_pdf_docx_html_are_accepted_after_extraction() -> None:
    # 这三格式已由 extract.py 提取成文本，parse_text 收到的是字符串，不该再拒绝。
    # 保留这条与上一条成对照：拒绝的只有真正不支持的格式。
    for name in ("a.pdf", "a.docx", "a.html", "a.htm"):
        assert parse_text("# 标题\n正文", name), name


def test_bytes_input_is_rejected() -> None:
    # 传字节说明调用方没解码，不能静默当文本处理
    with pytest.raises(ParseError):
        parse_text(b"abc", "a.txt")  # type: ignore[arg-type]


def test_no_suffix_falls_back_to_text() -> None:
    text = "# 标题\n正文\n"
    assert len(parse_text(text, "")) == 2
    assert len(parse_text(text, "noext")) == 2
