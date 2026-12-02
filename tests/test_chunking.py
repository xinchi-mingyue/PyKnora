"""M3-02 切分层测试。

覆盖四类：
1. 真实 fixtures 的结构（v1=4 片、v2=5 片、finance_secret=1 片）
2. 三条不变式（恒等 / 无缝不超重叠 / 非空白全覆盖）
3. 合成大文本（fixtures 太小，切不出 20 片，见文件末尾说明）
4. 边界与参数校验（硬切兜底、尾片合并、非法参数、区间不一致）

关于合成文本：tests/fixtures 里最大的文件只有 160 个非空白字符，
按 400 字切分每份只出 1 片，测不出重叠、测不出尾片、测不出跨片。
所以这里在测试内合成约 8000 字（不新增 fixture 文件，避免占用成员四的目录）。
"""

from __future__ import annotations

import itertools
from pathlib import Path

import pytest

from app.services.chunking import (
    DEFAULT_MAX_CHARS,
    DEFAULT_MIN_CHARS,
    DEFAULT_OVERLAP,
    ChunkingError,
    _ends_sentence,
    split,
)
from app.services.parsing import Block, parse_text

FIXTURES = Path(__file__).parent / "fixtures"

V1 = FIXTURES / "workspace-a" / "travel_policy_v1.md"
V2 = FIXTURES / "workspace-a" / "travel_policy_v2.md"
SECRET = FIXTURES / "workspace-b" / "finance_secret.md"


def _load(path: Path):
    text = path.read_text(encoding="utf-8")
    return text, split(parse_text(text, path.name), text)


# ---------------------------------------------------------------------------
# 一、真实 fixtures 的结构
# ---------------------------------------------------------------------------


def test_v1_yields_four_chunks():
    """v1 有 4 节正文，每节都远小于 400 字，所以一节一片。"""
    _, chunks = _load(V1)

    assert [c.chunk_no for c in chunks] == [1, 2, 3, 4]
    assert [c.section for c in chunks] == [
        "1. 适用范围",
        "2. 住宿标准",
        "3. 交通标准",
        "4. 餐饮补贴",
    ]


def test_v2_yields_five_chunks():
    """v2 比 v1 多「5. 变更说明」一节，故多一片。"""
    _, chunks = _load(V2)

    assert len(chunks) == 5
    assert chunks[-1].section == "5. 变更说明"
    assert "600 元" in chunks[-1].content


def test_secret_doc_is_single_chunk():
    """finance_secret 只有 123 字，整篇一片。"""
    _, chunks = _load(SECRET)

    assert len(chunks) == 1
    assert chunks[0].section == "财务机密制度（工作区 B 专用）"


def test_document_title_merged_into_first_section():
    """文档一级标题并入第一节，不单独成片。

    否则每份文档都会多出一片 11 字的纯标题碎片，检索命中后点开只有文档名。
    """
    _, chunks = _load(V1)

    first = chunks[0]
    assert first.content.startswith("# 差旅报销制度 v1")
    assert "## 1. 适用范围" in first.content
    # 归属记的是真节，不是文档标题
    assert first.section == "1. 适用范围"


# ---------------------------------------------------------------------------
# 二、三条不变式
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", [V1, V2, SECRET], ids=["v1", "v2", "secret"])
def test_content_equals_original_slice(path):
    """text[cs:ce] == content —— 切层的根本不变式。"""
    text, chunks = _load(path)

    for c in chunks:
        assert text[c.char_start : c.char_end] == c.content, (
            f"#{c.chunk_no} 偏移与内容脱节"
        )


@pytest.mark.parametrize("path", [V1, V2, SECRET], ids=["v1", "v2", "secret"])
def test_no_gap_and_overlap_within_limit(path):
    """相邻片：缝里只许是空白，且重叠不超过 overlap。

    注意「无缝」的准确含义：区间之间可能夹着被 trim 掉的行间空行（通常 2 个
    换行），那不算丢内容；真正的判据是缝里不能有任何非空白字符。
    """
    text, chunks = _load(path)

    for prev, cur in itertools.pairwise(chunks):
        if prev.section != cur.section:
            continue  # 跨节不要求连续，节间是空行

        gap = text[prev.char_end : cur.char_start]
        assert not gap.strip(), f"#{cur.chunk_no} 与前片之间丢了内容：{gap!r}"
        assert prev.char_end - cur.char_start <= DEFAULT_OVERLAP


@pytest.mark.parametrize("path", [V1, V2, SECRET], ids=["v1", "v2", "secret"])
def test_all_non_whitespace_covered(path):
    """非空白字符 100% 被某个片段覆盖（含标题）。

    漏字不会报错，只会让检索永远查不到那一段 —— 所以必须机器验。
    """
    text, chunks = _load(path)

    covered: set[int] = set()
    for c in chunks:
        covered.update(
            i for i in range(c.char_start, c.char_end) if not text[i].isspace()
        )

    missing = [i for i, ch in enumerate(text) if not ch.isspace() and i not in covered]
    assert not missing, (
        f"有 {len(missing)} 个非空白字符没被覆盖，首个位置 {missing[:5]}"
    )


# ---------------------------------------------------------------------------
# 三、合成大文本：重叠、跨片、重复句
# ---------------------------------------------------------------------------

# 这句话在合成文档里出现三次，用来验证「同一句多处出现时各自定位」
_REPEAT_SENTENCE = "员工出差住宿上限为每晚 500 元，超出部分需事前申请特批。"
_REPEAT_AT = (3, 17, 88)


def _synthetic_doc(n_clauses: int = 200) -> str:
    """约 8000 字、200 条的合成制度文本。

    条款编号是唯一的，便于失败时定位；第 3/17/88 条换成同一句话。
    """
    lines = ["# 合成制度文档", "", "## 1. 合成条款", ""]

    for i in range(1, n_clauses + 1):
        if i in _REPEAT_AT:
            body = _REPEAT_SENTENCE
        else:
            body = f"第{i}条：本条款用于验证切分边界与位置记录是否一致，内容不含语义。"
        lines.append(body)
        lines.append("")

    return "\n".join(lines)


@pytest.fixture(scope="module")
def synthetic():
    text = _synthetic_doc()
    chunks = split(parse_text(text, "synthetic.md"), text)
    return text, chunks


def test_synthetic_produces_enough_chunks(synthetic):
    """fixtures 切不出 20 片，这里必须能。这是「抽 20 片核对」的前提。"""
    text, chunks = synthetic

    assert len(text) > 7000
    assert len(chunks) >= 20, f"只切出 {len(chunks)} 片，不足以验证重叠与跨片"


def test_synthetic_invariants(synthetic):
    """大文本上三条不变式同样成立。"""
    text, chunks = synthetic

    assert all(text[c.char_start : c.char_end] == c.content for c in chunks)

    covered: set[int] = set()
    for c in chunks:
        covered.update(
            i for i in range(c.char_start, c.char_end) if not text[i].isspace()
        )
    assert all(i in covered for i, ch in enumerate(text) if not ch.isspace())

    for prev, cur in itertools.pairwise(chunks):
        gap = text[prev.char_end : cur.char_start]
        assert not gap.strip(), f"#{cur.chunk_no} 与前片之间丢了内容：{gap!r}"
        assert prev.char_end - cur.char_start <= DEFAULT_OVERLAP


def test_synthetic_overlap_actually_happens(synthetic):
    """重叠必须真的发生，否则「重叠 50 字」只是个没生效的参数。"""
    _, chunks = synthetic

    overlaps = [p.char_end - c.char_start for p, c in itertools.pairwise(chunks)]
    assert any(ov > 0 for ov in overlaps), "所有相邻片重叠都是 0，说明回退逻辑没生效"


def test_repeated_sentence_each_fully_covered_by_distinct_chunks(synthetic):
    """同一句出现三处：三处各自被不同的片段完整覆盖。

    这是「位置可信」唯一能被机器验证的证据，也是唯一能抓住
    「用 find 回填偏移」这类错误的断言（切片回原文相等抓不出来）。
    """
    text, chunks = synthetic

    offsets = []
    start = 0
    while True:
        idx = text.find(_REPEAT_SENTENCE, start)
        if idx < 0:
            break
        offsets.append(idx)
        start = idx + 1

    assert len(offsets) == 3, f"合成文本里应有 3 处重复句，实际 {len(offsets)}"

    covering = []
    for off in offsets:
        end = off + len(_REPEAT_SENTENCE)
        hit = [c.chunk_no for c in chunks if c.char_start <= off and end <= c.char_end]
        assert hit, f"位置 {off} 的重复句没有任何片段完整覆盖（被切断了）"
        covering.append(hit[0])

    assert len(set(covering)) == 3, f"三处重复句落在相同片段上：{covering}"


def test_no_chunk_shorter_than_min_chars_in_multi_chunk_sections(synthetic):
    """多片节里不允许出现小于 min_chars 的碎片（尾片已并入前片）。"""
    text, chunks = synthetic

    by_section: dict[str | None, list] = {}
    for c in chunks:
        by_section.setdefault(c.section, []).append(c)

    for section, group in by_section.items():
        if len(group) < 2:
            continue  # 天然短节允许只有一片且很短
        for c in group:
            assert len(c.content.strip()) >= DEFAULT_MIN_CHARS, (
                f"节 {section!r} 的 #{c.chunk_no} 只有 {len(c.content.strip())} 字"
            )


def test_cut_lands_on_sentence_end_when_one_exists(synthetic):
    """窗口内存在句末时，切点必须落在句末 —— 这是「不切断句子」的端到端证据。

    为什么要这条：`_ends_sentence` 的单测只证明规则写对了，不证明 `_cut_point`
    真的用了它。我把 `_ends_sentence` 改成恒 False（退化成纯字符硬切）做变异，
    当时只有那条单测失败，恒等/覆盖/重叠全都照过 —— 因为硬切只是切得难看，
    并不会让切片对不上原文。所以必须再加这条：只要窗口里有句号，就不许切在字中间。
    """
    text, chunks = synthetic

    section_end = {}
    for c in chunks:
        section_end[c.section] = c.char_end

    checked = 0
    for i, c in enumerate(chunks):
        nxt = chunks[i + 1] if i + 1 < len(chunks) else None
        if nxt is not None and nxt.section == c.section:
            window_end = min(c.char_start + DEFAULT_MAX_CHARS, section_end[c.section])
            has_end = any(
                _ends_sentence(text, k) for k in range(c.char_start + 1, window_end)
            )
            if has_end:
                assert _ends_sentence(text, c.char_end - 1), (
                    f"#{c.chunk_no} 窗口内有句末却切在字中间，末尾 12 字：{c.content[-12:]!r}"
                )
                checked += 1

    assert checked >= 10, f"只检查了 {checked} 个切点，样本不足"


def test_chunk_no_is_contiguous_from_one(synthetic):
    _, chunks = synthetic

    assert [c.chunk_no for c in chunks] == list(range(1, len(chunks) + 1))


def test_source_position_shape(synthetic):
    """source_position 的键必须与契约议题三一致，多了少了成员四都对不上。"""
    _, chunks = synthetic

    pos = chunks[0].source_position
    assert set(pos) == {"char_start", "char_end", "section"}
    assert pos["char_start"] == chunks[0].char_start
    assert pos["char_end"] == chunks[0].char_end


# ---------------------------------------------------------------------------
# 四、边界与参数
# ---------------------------------------------------------------------------


def test_hard_cut_when_no_sentence_end():
    """没有任何句末标点时退化为硬切：每片正好 max_chars，重叠正好 overlap。"""
    text = "字" * 1000
    chunks = split(parse_text(text, "a.txt"), text, max_chars=400, overlap=50)

    assert len(chunks) == 3
    assert [c.char_start for c in chunks] == [0, 350, 700]
    assert all(len(c.content) <= 400 for c in chunks)


def test_short_tail_merged_into_previous():
    """410 字无标点：尾片只剩 60 字，应并入前片而不是留一片碎片。"""
    text = "字" * 410
    chunks = split(parse_text(text, "a.txt"), text, max_chars=400, overlap=50)

    assert len(chunks) == 1
    assert len(chunks[0].content) == 410


def test_naturally_short_section_not_merged_away():
    """天然短节（整节就一句）不合并，否则会把唯一的一片并没了。"""
    text = "## 1. 短节\n只有一句话。\n\n## 2. 另一节\n也只有一句。\n"
    blocks = parse_text(text, "a.md")
    chunks = split(blocks, text)

    assert len(chunks) == 2
    assert [c.section for c in chunks] == ["1. 短节", "2. 另一节"]


def test_english_period_only_ends_sentence_before_whitespace():
    """英文句点：后面是空白才算句末，否则「第 3.2 条」会被劈开。"""
    s = "参见第 3.2 条"

    assert not _ends_sentence(s, s.index(".")), "小数点被误判为句末"
    assert _ends_sentence("结束. 下一句", 2), "真正的英文句末没被识别"
    assert _ends_sentence("结尾.", 2), "文本末尾的句点应算句末"
    assert _ends_sentence("先这样。再说", 3), "中文句号应无条件算句末"


def test_decimal_not_split_across_chunks():
    """含小数点的长文本里，切点不应落在「3.2」的句点上。"""
    sentence = "本公司差旅标准参见第 3.2 条与第 5.1 条的具体规定，按此执行。"
    text = sentence * 40
    chunks = split(parse_text(text, "a.txt"), text, max_chars=400, overlap=50)

    for c in chunks[:-1]:
        assert not c.content.endswith("3."), f"#{c.chunk_no} 切点落在小数点后"
        assert not c.content.endswith("5."), f"#{c.chunk_no} 切点落在小数点后"


def test_empty_blocks_returns_empty_list():
    assert split([], "任何文本") == []


def test_overlap_must_be_less_than_max_chars():
    text = "字" * 100
    blocks = parse_text(text, "a.txt")

    with pytest.raises(ChunkingError):
        split(blocks, text, max_chars=100, overlap=100)

    with pytest.raises(ChunkingError):
        split(blocks, text, max_chars=100, overlap=-1)

    with pytest.raises(ChunkingError):
        split(blocks, text, max_chars=0)


def test_block_text_mismatch_rejected():
    """block.text 与区间对不上时必须报错，而不是默默切出错位的片段。"""
    text = "一二三四五"
    bad = [Block(text="错的", char_start=0, char_end=2, section=None, kind="paragraph")]

    with pytest.raises(ChunkingError):
        split(bad, text)


def test_block_range_out_of_bounds_rejected():
    text = "短"
    bad = [Block(text="短", char_start=0, char_end=99, section=None, kind="paragraph")]

    with pytest.raises(ChunkingError):
        split(bad, text)


def test_defaults_are_the_documented_values():
    """参数默认值写死在这里，防止有人调参后忘了同步文档口径。"""
    assert (DEFAULT_MAX_CHARS, DEFAULT_OVERLAP, DEFAULT_MIN_CHARS) == (400, 50, 80)
