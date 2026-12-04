"""证据门控与引用校验（Day03，成员四：M4-1 / M4-2 / M4-3）。

本模块只做两件事，都不做授权决策：

1. **证据门控**：检索回来的候选能不能进入生成（`gate`）。
2. **引用校验**：模型写出的 `[E1]..[En]` 能不能变成引用记录（`validate_citations`），
   以及旧引用还能不能打开（`verify_stored_citation`）。

授权一律走 `app.auth.policy`：本模块只**调用**它，不复制角色表，也不自己判角色。
真正的权限结论永远由 `require()` / `require_in()` 给出。

实现级别（如实声明，不夸大）：

- 规则门控：无候选 / 最高分低于阈值 / 关键事实形态缺失 / 多版本数值冲突。
- **语义充分性判别器未实现**：像「证据讲的是外部顾问，问的是公司员工」这类
  对象不匹配，规则层拦不住（见 `tests/test_evidence_gate.py` 的已知缺口用例）。
  接入口预留在 `gate()`：判别器上线后，在规则判定为 SUPPORTED 之后再调用它。

阈值 `EVIDENCE_MIN_SCORE` 由环境变量配置（`.env` 经 `app.config` 加载）。
**默认不设阈值**：等 M3-1 的检索 `score` 上线、拿到基线分数分布后再回填，
不要在这里硬编码一个没有依据的数字。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from psycopg import Connection

from app import errors
from app.auth import policy
from app.auth.identity import Principal
from app.repositories import indexing as indexing_repo
from app.repositories import memberships as membership_repo

# ---------------------------------------------------------------- 判定结果

SUPPORTED = "SUPPORTED"
INSUFFICIENT = "INSUFFICIENT"
CONFLICTING = "CONFLICTING"

# 引用复核使用的动作词：查看文档与版本、打开引用（契约 A4.1，6 个动作之一）。
READ_ACTION = "document:read"

# 引用编号：只认管线分配的 `[E1]..[En]`。
_CITATION_RE = re.compile(r"\[E(\d+)\]")
_NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_DATE_RE = re.compile(
    r"\d{4}\s*年|\d{1,2}\s*月|\d{1,2}\s*[日号]|\d{1,2}\s*[:：]\s*\d{2}"
)

# 问句里出现这些词，说明用户想要一个「金额」或「日期」形态的事实。
_AMOUNT_HINTS = ("多少", "金额", "上限", "补贴", "报销", "费用", "标准", "封顶", "几元")
_DATE_HINTS = ("几号", "哪天", "什么时候", "日期", "时间", "几点", "多久", "何时")

# 存在性问句（"有没有/是否/…吗"）：问的是"有没有这件事"，不是"数字是多少"。
# 证据只"提到"这个主题（如"搭乘班车等，可咨询入职引导人"）并不构成
# "公司提供免费班车"的证据——这就是 05-失败样本记录里的 FS-03（Q31）。
_EXISTENCE_HINTS = ("有没有", "有无", "是否", "能否", "可不可以", "是不是", "对不对")
# 证据里出现这些肯定谓词，才认为它在"断言存在/提供"，而不只是提及。
# 注意：故意不收"可以/可"——"可咨询入职引导人"这类句式不是承诺。
_AFFIRMATIVE_MARKERS = (
    "提供",
    "免费",
    "享有",
    "享受",
    "允许",
    "支持",
    "包含",
    "属于",
    "发放",
    "报销",
    "补贴",
    "赠送",
    "配备",
    "设有",
    "保障",
    "安排",
)


@dataclass(frozen=True)
class EvidenceDecision:
    """门控结论。`reason` 会被写进运行记录，便于复盘为什么拒答。"""

    decision: str
    reason: str
    supporting: tuple[int, ...] = ()

    @property
    def allowed(self) -> bool:
        """只有 SUPPORTED 才允许进入生成。"""
        return self.decision == SUPPORTED


@dataclass(frozen=True)
class CitationCheck:
    """一次引用校验的结果：通过的引用 + 被剔除的编号及原因。"""

    citations: list[dict] = field(default_factory=list)
    dropped: list[dict] = field(default_factory=list)


# ---------------------------------------------------------------- 阈値


def min_score() -> float | None:
    """证据分数下限；未配置或非法一律返回 None（即不按分数拦）。"""
    raw = (os.environ.get("EVIDENCE_MIN_SCORE") or "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if value > 0 else None


def _best_score(hits: Sequence[Mapping[str, Any]]) -> float | None:
    """候选里的最高分；没有任何候选带分（如 keyword 模式）时返回 None。"""
    scores: list[float] = []
    for hit in hits:
        value = hit.get("score")
        if value is None:
            continue
        try:
            scores.append(float(value))
        except (TypeError, ValueError):
            continue
    return max(scores) if scores else None


# ---------------------------------------------------------------- 事实形态


def _numbers(text: str) -> list[str]:
    """按出现顺序去重，保留问句里点名的数字（版本号、金额都算）。"""
    seen: list[str] = []
    for value in _NUMBER_RE.findall(text or ""):
        if value not in seen:
            seen.append(value)
    return seen


def _expects_amount(question: str) -> bool:
    return any(hint in question for hint in _AMOUNT_HINTS)


def _expects_date(question: str) -> bool:
    return any(hint in question for hint in _DATE_HINTS)


def _has_number(text: str) -> bool:
    return _NUMBER_RE.search(text) is not None


def _has_date(text: str) -> bool:
    return _DATE_RE.search(text) is not None


def _asks_existence(question: str) -> bool:
    """问句是不是"有没有/是否…吗"这类存在性问句。"""
    text = (question or "").strip()
    if any(hint in text for hint in _EXISTENCE_HINTS):
        return True
    return text.rstrip("？?。.！! ").endswith("吗")


def _has_affirmative(text: str) -> bool:
    """证据里有没有"提供/免费/享有"这类肯定谓词（只提及不算）。"""
    return any(marker in text for marker in _AFFIRMATIVE_MARKERS)


# ---------------------------------------------------------------- 门控


def gate(
    hits: Sequence[Mapping[str, Any]],
    question: str,
    threshold: float | None = None,
) -> EvidenceDecision:
    """判断候选证据够不够支撑一次回答（规则版）。

    判定顺序（先便宜后贵，任一条不满足即停）：

    1. 无候选 → `NO_EVIDENCE`
    2. 最高分低于阈值 → `LOW_SCORE`（没有分或没配阈值时跳过）
    3. 问句点名了数字，证据里找不到 → `MISSING_KEY_FACT`
    4. 问句点名多个数字，但它们只分散在不同片段里 → `VERSION_CONFLICT`
    5. 问的是金额/日期，证据里没有对应形态 → `MISSING_KEY_FACT`
    6. 是存在性问句，但证据只有"提及"、没有"提供/免费/享有"这类肯定谓词
       → `MISSING_KEY_FACT`（05 的 FS-03 / Q31）
    7. 其余 → `EVIDENCE_OK`

    已知缺口：第 7 步不判断「证据讲的是不是同一个对象」。语义判别器接入点就在这里。
    """
    hits = list(hits)
    if not hits:
        return EvidenceDecision(INSUFFICIENT, "NO_EVIDENCE")

    limit = min_score() if threshold is None else threshold
    best = _best_score(hits)
    if best is not None and limit is not None and best < limit:
        return EvidenceDecision(INSUFFICIENT, "LOW_SCORE")

    texts = [str(hit.get("content") or "") for hit in hits]
    joined = "\n".join(texts)

    numbers = _numbers(question)
    if numbers:
        missing = [value for value in numbers if value not in joined]
        if missing:
            return EvidenceDecision(INSUFFICIENT, "MISSING_KEY_FACT")
        # 多个数字分散在不同片段里 → 版本/来源冲突，不擅自选一个
        if len(numbers) > 1 and not any(
            all(value in text for value in numbers) for text in texts
        ):
            return EvidenceDecision(CONFLICTING, "VERSION_CONFLICT")

    if _expects_amount(question) and not any(_has_number(text) for text in texts):
        return EvidenceDecision(INSUFFICIENT, "MISSING_KEY_FACT")
    if _expects_date(question) and not any(_has_date(text) for text in texts):
        return EvidenceDecision(INSUFFICIENT, "MISSING_KEY_FACT")

    # 存在性问句：证据必须出现肯定谓词，否则只是"提到了这个主题"，
    # 不能据此回答"有/提供/免费"（05-失败样本记录 FS-03 / Q31）。
    # 这是启发式：会把"员工可搭乘班车"这类没有肯定谓词的合法证据也拒掉，
    # 属保守误拒，待语义判别器（G-1）上线后替换。
    if _asks_existence(question) and not any(_has_affirmative(text) for text in texts):
        return EvidenceDecision(INSUFFICIENT, "MISSING_KEY_FACT")

    supporting = tuple(
        index
        for index, text in enumerate(texts, start=1)
        if not numbers or all(value in text for value in numbers)
    )
    if not supporting:
        supporting = tuple(range(1, len(texts) + 1))
    return EvidenceDecision(SUPPORTED, "EVIDENCE_OK", supporting)


# ---------------------------------------------------------------- 引用校验


def _quote_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _position(raw: Any) -> tuple[int, int]:
    """`source_position` 可能是 dict，也可能是 JSON 字符串。"""
    if isinstance(raw, dict):
        data = raw
    else:
        try:
            data = json.loads(raw or "{}")
        except (TypeError, ValueError):
            return 0, 0
    try:
        return int(data.get("char_start", 0)), int(data.get("char_end", 0))
    except (AttributeError, TypeError, ValueError):
        return 0, 0


def _check_hit(
    conn: Connection,
    principal: Principal,
    hit: Mapping[str, Any],
) -> tuple[str | None, dict | None]:
    """单条候选的复核。通过返回 `(None, 引用记录)`，否则返回 `(原因, None)`。"""
    chunk_id = str(hit.get("chunk_id") or "")
    ctx = indexing_repo.get_chunk_context(conn, chunk_id)
    if ctx is None:
        return "CHUNK_NOT_FOUND", None
    if ctx["deleted_at"] is not None:
        return "DOCUMENT_DELETED", None
    if ctx["workspace_id"] != str(hit.get("workspace_id") or ""):
        return "WORKSPACE_MISMATCH", None
    if ctx["version_id"] != str(hit.get("document_version_id") or ""):
        return "VERSION_MISMATCH", None
    if (
        indexing_repo.get_current_version_id(conn, ctx["document_id"])
        != ctx["version_id"]
    ):
        return "STALE_VERSION", None

    # 撤权即时生效：按当前 memberships 重新判一次可读性（不信任会话创建时的结果）
    role = membership_repo.get_role(conn, principal.user_id, ctx["workspace_id"])
    if READ_ACTION not in policy.permissions_of(role):
        return "FORBIDDEN", None

    content = str(ctx["content"] or "")
    if hit.get("content") is not None and str(hit["content"]) != content:
        return "CONTENT_CHANGED", None

    start, end = _position(hit.get("source_position"))
    return None, {
        "chunk_id": ctx["chunk_id"],
        "document_id": ctx["document_id"],
        "document_version_id": ctx["version_id"],
        "document_name": ctx["document_name"],
        "start_offset": start,
        "end_offset": end,
        "quote_hash": _quote_hash(content),
        "source_position": hit.get("source_position"),
    }


def validate_citations(
    conn: Connection,
    principal: Principal,
    hits: Sequence[Mapping[str, Any]],
    text: str,
) -> CitationCheck:
    """把模型输出里的 `[E#]` 变成引用记录；越界或复核失败的整条丢弃。

    编号由**管线**按候选顺序分配（E1 = hits[0]），不信任模型自报的 id。
    重复编号只保留第一次；全部被剔除时由调用方降级为拒答。
    """
    by_index = {index: hit for index, hit in enumerate(hits, start=1)}
    citations: list[dict] = []
    dropped: list[dict] = []
    seen: set[int] = set()

    for raw in _CITATION_RE.findall(text or ""):
        index = int(raw)
        if index in seen:
            continue
        seen.add(index)

        hit = by_index.get(index)
        if hit is None:
            dropped.append({"index": index, "reason": "OUT_OF_RANGE"})
            continue
        reason, record = _check_hit(conn, principal, hit)
        if reason is not None or record is None:
            dropped.append({"index": index, "reason": reason or "INVALID"})
            continue
        citations.append(record)

    return CitationCheck(citations=citations, dropped=dropped)


def verify_stored_citation(
    conn: Connection,
    principal: Principal,
    chunk_id: str,
    document_version_id: str,
    quote_hash: str,
) -> dict:
    """打开一条**已落库**引用前的复核（读取侧二次授权）。

    撤权、删除、版本切换、片段被替换，任一不满足都按 404 处理：
    旧链接不能恢复受限内容，错误体也不带出标题或正文。
    """
    ctx = indexing_repo.get_chunk_context(conn, chunk_id)
    if ctx is None or ctx["deleted_at"] is not None:
        raise errors.not_found("引用不存在")
    if ctx["version_id"] != str(document_version_id):
        raise errors.not_found("引用不存在")
    if (
        indexing_repo.get_current_version_id(conn, ctx["document_id"])
        != ctx["version_id"]
    ):
        raise errors.not_found("引用不存在")

    role = membership_repo.get_role(conn, principal.user_id, ctx["workspace_id"])
    if READ_ACTION not in policy.permissions_of(role):
        raise errors.not_found("引用不存在")

    content = str(ctx["content"] or "")
    if _quote_hash(content) != str(quote_hash):
        raise errors.not_found("引用不存在")

    start, end = _position(ctx["source_position"])
    return {
        "chunk_id": ctx["chunk_id"],
        "document_id": ctx["document_id"],
        "document_version_id": ctx["version_id"],
        "document_name": ctx["document_name"],
        "content": content,
        "source_position": ctx["source_position"],
        "start_offset": start,
        "end_offset": end,
        "quote_hash": _quote_hash(content),
    }
