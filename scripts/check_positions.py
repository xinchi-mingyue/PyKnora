"""位置自检：把一份文本的 Block / Chunk 表打出来，并验证位置是否可信。

用法
    python scripts/check_positions.py [文件路径]

不给参数时跑 tests/fixtures/workspace-a/travel_policy_v1.md。

它检查三件事，任一不成立就退出码 1：
    1. text[char_start:char_end] == text/content （区间与内容不脱节）
    2. 非空白字符 100% 被某个片段覆盖（没漏字）
    3. 相邻片之间缝里只许是空白（没丢内容）

「同一句出现在三处、各自落在不同片段」这条不在这里查：它需要专门的重复句
样本，放在 tests/test_chunking.py 里用合成文本验（fixtures 太小，重复句验
不出来）。脚本只负责把真实文件的片段表摆出来给人看。

不碰数据库、不写任何文件。
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import itertools

from app.services.chunking import split
from app.services.parsing import parse_text

DEFAULT = "tests/fixtures/workspace-a/travel_policy_v1.md"


def main(argv: list[str]) -> int:
    rel = argv[1] if len(argv) > 1 else DEFAULT
    path = Path(rel)

    if not path.exists():
        print(f"[X] 文件不存在：{rel}")
        return 2

    text = path.read_text(encoding="utf-8")
    blocks = parse_text(text, path.name)
    chunks = split(blocks, text)

    print(f"文件：{rel}")
    print(
        f"文本长度 {len(text)} 字符，Block {len(blocks)} 个，Chunk {len(chunks)} 个\n"
    )

    print("片段表")
    print(f"{'#':>3}  {'区间':>13}  {'长度':>4}  节")
    for c in chunks:
        span = f"[{c.char_start},{c.char_end})"
        print(
            f"{c.chunk_no:>3}  {span:>13}  {c.char_end - c.char_start:>4}  {c.section}"
        )
        head = c.content[:40].replace("\n", "\\n")
        print(f"      {head}{'…' if len(c.content) > 40 else ''}")

    failures: list[str] = []

    for c in chunks:
        if text[c.char_start : c.char_end] != c.content:
            failures.append(f"#{c.chunk_no} 区间与内容不一致")

    covered: set[int] = set()
    for c in chunks:
        covered.update(
            i for i in range(c.char_start, c.char_end) if not text[i].isspace()
        )
    missing = [i for i, ch in enumerate(text) if not ch.isspace() and i not in covered]
    if missing:
        failures.append(f"{len(missing)} 个非空白字符未被覆盖，首个位置 {missing[0]}")

    for prev, cur in itertools.pairwise(chunks):
        if prev.section != cur.section:
            continue
        gap = text[prev.char_end : cur.char_start]
        if gap.strip():
            failures.append(f"#{prev.chunk_no}→#{cur.chunk_no} 之间丢了内容 {gap!r}")

    print("\n自检")
    print(
        f"  [{'OK' if not any('不一致' in f for f in failures) else 'X'}] 区间 == 内容"
    )
    print(
        f"  [{'OK' if not missing else 'X'}] 非空白字符覆盖 {len(covered)}/{sum(1 for ch in text if not ch.isspace())}"
    )
    print(
        f"  [{'OK' if not any('丢了内容' in f for f in failures) else 'X'}] 相邻片不丢内容"
    )

    if failures:
        print()
        for f in failures:
            print(f"  [X] {f}")
        return 1

    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
