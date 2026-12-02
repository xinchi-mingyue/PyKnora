"""M3-03 哈希层测试。

覆盖四类：
1. 议题二的核心口径（S8 的 A/B/C 三段必须同哈希）
2. 跨平台一致性的代理证据（固定向量 + 源码零平台依赖）
3. 幂等、换行、全半角、中文编号不被改写
4. 边界（空文本、非 str 入参、尾部空行、行首缩进）

关于「跨平台」：今天没有 Linux CI，能做到的最强证据是两条 ——
把某段文本的哈希写死成常量（任何平台都必须算出同一个值），以及用 AST 静态
检查这个模块没引用 os / locale / open。真正的 Linux 实跑留待 Day3 CI，
02 文档里会如实写成「未在 Linux 实机验证，仅有代理证据」。
"""

from __future__ import annotations

import ast
import hashlib
from pathlib import Path

import pytest

from app.services.normalize import (
    EMPTY_SHA256,
    NormalizeError,
    content_sha256,
    normalize,
)

# S8 的三段样例：同一内容的三种「保存形态」
S8_A = (
    "\ufeff# 标题\r\n\r\n金额 500 元（含税）  \r\n"  # BOM + CRLF + 行尾空格 + 全角括号
)
S8_B = "# 标题\n\n金额 500 元(含税)\n"  # 干净形态
S8_C = "# 标题\n\n金额 500 元（含税）"  # 无行尾空格、无结尾换行

# 固定向量：这段文本的哈希写死在这里，任何平台都必须一致。
# 改动 normalize 的任何一条规则都会打破它 —— 这正是它的作用。
FIXED_TEXT = (
    "# 差旅报销制度 v1\n\n## 1. 适用范围\n"
    "本制度适用于公司全体员工的国内出差报销。\n\n"
    "## 2. 住宿标准\n员工出差住宿上限为每晚 500 元，超出部分需事前申请特批。\n"
)
FIXED_SHA256 = "53e0f8d14931e92ba4620b5ed95965f80c37723c7c249652d7f3e2c9c65314ca"


# ---------------------------------------------------------------------------
# 一、议题二的核心口径
# ---------------------------------------------------------------------------


def test_s8_three_forms_share_one_hash():
    """BOM / CRLF / 行尾空格 / 全角括号 都不影响哈希。

    这条过不了，增量索引整张卡失去意义：用户在 Word 里「另存一次」就会
    被判成内容变更，每次保存都新建一个版本。
    """
    hashes = {content_sha256(s) for s in (S8_A, S8_B, S8_C)}

    assert len(hashes) == 1, f"三段样例算出了 {len(hashes)} 个不同哈希：{hashes}"


def test_s8_three_forms_normalize_to_identical_text():
    """不只是哈希相同，规范化后的文本也要逐字节相同。"""
    expected = "# 标题\n\n金额 500 元(含税)"

    assert normalize(S8_A) == expected
    assert normalize(S8_B) == expected
    assert normalize(S8_C) == expected


def test_fixed_vector_is_stable():
    """固定向量：跨平台一致性的代理证据。

    这个常量是任何平台上都必须成立的值。它一变，说明规范化规则被改过，
    而改规则意味着全库已存的 content_sha256 全部失效。
    """
    assert content_sha256(FIXED_TEXT) == FIXED_SHA256


def test_hash_equals_sha256_of_normalized_text():
    """content_sha256(x) 必须等于 sha256(normalize(x))，不能是别的输入。"""
    expected = hashlib.sha256(normalize(FIXED_TEXT).encode("utf-8")).hexdigest()

    assert content_sha256(FIXED_TEXT) == expected


def test_hash_format_is_lowercase_hex_64():
    """64 位小写十六进制，直接进 document_versions.content_sha256（TEXT）。"""
    digest = content_sha256("任意内容")

    assert len(digest) == 64
    assert digest == digest.lower()
    assert all(ch in "0123456789abcdef" for ch in digest)


# ---------------------------------------------------------------------------
# 二、跨平台：源码里不许有平台依赖
# ---------------------------------------------------------------------------

_SOURCE = (
    Path(__file__).parent.parent / "app" / "services" / "normalize.py"
).read_text(encoding="utf-8")
_TREE = ast.parse(_SOURCE)


def test_no_platform_dependent_imports():
    """只许 import hashlib（+ __future__）。

    多一个 os 就可能有人写出 os.linesep；多一个 locale 就可能跟着系统语言变。
    用白名单而不是黑名单，是因为黑名单永远漏。
    """
    imported = set()
    for node in ast.walk(_TREE):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])

    assert imported <= {"__future__", "hashlib"}, f"出现了计划外的依赖：{imported}"


def test_no_open_or_linesep_or_locale_usage():
    """不许用 open() 读文件、不许用 os.linesep、不许碰 locale。"""
    calls = [
        node.func.id
        for node in ast.walk(_TREE)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
    ]
    attrs = [node.attr for node in ast.walk(_TREE) if isinstance(node, ast.Attribute)]

    assert "open" not in calls, "不该在规范化函数里读文件"
    assert "linesep" not in attrs, "不许用 os.linesep"
    assert "locale" not in attrs, "不许碰 locale"


def test_encode_is_explicitly_utf8():
    """encode 必须显式指定 utf-8，不能靠默认值。"""
    encodes = [
        node
        for node in ast.walk(_TREE)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "encode"
    ]

    assert encodes, "没找到 encode 调用"
    for node in encodes:
        assert node.args, "encode 没传编码"
        assert isinstance(node.args[0], ast.Constant)
        assert node.args[0].value == "utf-8"


# ---------------------------------------------------------------------------
# 三、幂等与各项归一规则
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        S8_A,
        S8_B,
        FIXED_TEXT,
        "\ufeff\ufeff双 BOM 也要幂等\r\r",
        "   \n\n  ",
        "①②③ 一、二、\n\n\n",
        "行首缩进\n    四个空格\n",
        "",
    ],
    ids=["s8a", "s8b", "fixed", "double-bom", "blank", "numbering", "indent", "empty"],
)
def test_normalize_is_idempotent(text):
    """normalize(normalize(x)) == normalize(x)。

    这条不是洁癖：2A 可能在写入前先规范化一次缓存起来，如果重复规范化还会
    变，哈希就会随调用次数漂移，而两边都不知道。
    """
    once = normalize(text)

    assert normalize(once) == once


def test_double_bom_stripped_completely():
    """开头连续多个 BOM 必须一次剥干净。

    这是实测出来的：第一版实现「只剥开头一个」，双 BOM 文本规范化一次还剩
    一个 BOM，再来一次才干净 —— 幂等当场破掉。双 BOM 在 Word/Excel 导出和
    文件拼接时真的会出现。
    """
    assert normalize("\ufeff\ufeff\ufeff正文") == "正文"


def test_crlf_and_lf_produce_identical_bytes():
    """CRLF 版与 LF 版规范化后，编码出来的字节也要相等。"""
    crlf = normalize("第一行\r\n第二行\r\n")
    lf = normalize("第一行\n第二行\n")

    assert crlf == lf
    assert crlf.encode("utf-8") == lf.encode("utf-8")


def test_lone_cr_is_treated_as_newline():
    """老 Mac 风格的孤立 \\r 也要当换行，不能留在正文里。"""
    assert normalize("第一行\r第二行") == "第一行\n第二行"


@pytest.mark.parametrize(
    "wide,narrow",
    [
        ("（500）", "(500)"),
        ("５００", "500"),
        ("ＡＢＣ", "ABC"),
        ("ａｂｃ", "abc"),
        ("甲；乙", "甲;乙"),
        ("甲：乙", "甲:乙"),
        ("甲！乙", "甲!乙"),
    ],
    ids=["paren", "digits", "upper", "lower", "semicolon", "colon", "excl"],
)
def test_fullwidth_and_halfwidth_hash_the_same(wide, narrow):
    """全角 ASCII 区的字符与对应半角视为同一内容。"""
    assert content_sha256(wide) == content_sha256(narrow)


def test_chinese_numbering_is_preserved():
    """①②③、㈠、Ⅳ、一、二、 规范化后原样不变。

    这条是「不用 NFKC」的可执行证据。NFKC 会把 ① 变成 1、㈠ 变成 (一)、
    Ⅳ 变成 IV，而条款编号正是用户提问时会输入的东西。
    """
    for text in (
        "①②③",
        "㈠",
        "Ⅳ",
        "一、二、三、",
        "（一）（二）".replace("（", "〔").replace("）", "〕"),
    ):
        assert normalize(text) == text, f"{text!r} 被改写了 → {normalize(text)!r}"


def test_fullwidth_space_at_line_end_removed():
    """行尾全角空格也要去掉（先转半角再 rstrip 的直接效果）。"""
    assert normalize("金额 500 元\u3000\u3000\n") == "金额 500 元"


def test_trailing_blank_lines_removed():
    """结尾连续空行与换行全部去掉。"""
    assert normalize("正文\n\n\n\n") == "正文"
    assert normalize("正文\n  \n\t\n") == "正文"


def test_leading_indent_and_inner_blank_lines_preserved():
    """行首缩进、段中空行保留 —— 它们是内容的一部分。"""
    text = "标题\n\n    缩进的第二段\n\n第三段"

    assert normalize(text) == text
    assert content_sha256("段落\n\n    缩进") != content_sha256("段落\n缩进")


def test_bom_in_the_middle_is_content():
    """正文中间的 U+FEFF 是内容，只有开头的才是编码标记。"""
    assert normalize("前\ufeff后") == "前\ufeff后"


# ---------------------------------------------------------------------------
# 四、边界
# ---------------------------------------------------------------------------


def test_empty_text_hashes_to_empty_digest():
    """空文本不报错，返回空串的固定摘要。

    空文档在解析层就被 EmptyDocument 挡掉了，这里只保证不炸、且值可预期。
    """
    assert normalize("") == ""
    assert content_sha256("") == EMPTY_SHA256
    assert (
        EMPTY_SHA256
        == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
    )


def test_whitespace_only_text_normalizes_to_empty():
    """纯空白规范化后为空 —— 所以纯空白文档与空文档同哈希，这是有意的。"""
    assert normalize("   \n\t \n") == ""
    assert content_sha256("   \n\t \n") == EMPTY_SHA256


def test_bytes_input_rejected():
    """传字节必须报错：编码探测是调用方的事，这里只收 str。"""
    with pytest.raises(NormalizeError):
        normalize(b"\xe4\xb8\xad")  # type: ignore[arg-type]

    with pytest.raises(NormalizeError):
        content_sha256(b"abc")  # type: ignore[arg-type]
