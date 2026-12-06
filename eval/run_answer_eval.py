"""Day05：问答层评测（补齐 `run_eval.py` 的检索层代理口径）。

为什么需要它（`docs/Day03/02-固定评测集与口径.md` §3.6 / §6.2 已写明）：
    `run_eval.py` 对 abstain 题的判据是 `len(items) == 0`，这是**检索层代理值**，
    两个方向都失效：keyword 下任何问句都无命中 → 恒真；trgm/fusion 下任何问句
    都有返回 → 恒假。所以那 5 道题的结果不能进任何验收结论。
    真正的拒答必须按问答链路的终态判：`status == "abstained"` 且 `citations == []`。

    本脚本走真实 HTTP 链路（建会话 → 提问 → 同步 JSON），因此能拿到三样
    `run_eval.py` 拿不到的东西：终态 status、引用列表、gate_reason。
    它不替代 `run_eval.py`——检索层的 recall/precision 仍由那边测；两者互补。

判据（answer 要三关全过，缺一不可）：
    answer   : status == "completed"
               且引用非空
               且引用文档命中 gold_document          → document_hit
               且引用片段正文包含至少一个 expected_fact → fact_hit
               只有 document_hit 而不看 fact_hit 会放过"引对了文档、引错了段落"的情况
    abstain  : status == "abstained" 且 citations == []
    deny     : 建会话即返回 404（A 的凭证去开 B 的库）

用法（连哪个库由 .env 的 DATABASE_URL 决定）：
    CHAT_RETRIEVAL_MODE=fusion EVIDENCE_MIN_SCORE=0.13 \
        uv run python eval/run_answer_eval.py \
            --out eval/results/day05_answer_fusion_stub.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sys
import time
import unicodedata
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
# 让 `import baseline` 在 `python -m eval.xxx` 与直接执行脚本两种方式下
# 都命中 eval/baseline.py，而不是撞上同名的其它模块。
sys.path.insert(0, str(ROOT / "eval"))

import psycopg
from fastapi.testclient import TestClient

from app.auth.identity import issue_token
from app.main import app

STATE = ROOT / "eval" / "seed_state.json"
DATASET = ROOT / "eval" / "rag_eval_set.json"


def norm(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * p) - 1)
    return round(ordered[index], 2)


def _headers(user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_token(user_id)}"}


def _open_conversation(
    client: TestClient, wid: str, kid: str, user_id: str
) -> tuple[int, dict]:
    response = client.post(
        f"/workspaces/{wid}/conversations",
        headers=_headers(user_id),
        json={"kb_ids": [kid], "title": "eval"},
    )
    payload = response.json() if response.status_code == 201 else {}
    return response.status_code, payload


def _ask(
    client: TestClient, conversation_id: str, user_id: str, question: str
) -> tuple[int, dict, float]:
    started = time.perf_counter()
    response = client.post(
        f"/conversations/{conversation_id}/messages",
        headers=_headers(user_id),
        json={"content": question},
    )
    elapsed = (time.perf_counter() - started) * 1000
    body = response.json() if response.status_code == 200 else {}
    return response.status_code, body, elapsed


def _load_chunk_contents(chunk_ids: set[str]) -> dict[str, str]:
    """按引用片段 id 取正文——judge fact_hit 需要看片段里到底写了什么。"""
    if not chunk_ids:
        return {}
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT id::text, content FROM indexed_chunks WHERE id = ANY(%s::uuid[])",
            (list(chunk_ids),),
        )
        return dict(cur.fetchall())


def run(out_path: Path) -> int:
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    state = json.loads(STATE.read_text(encoding="utf-8"))
    ws_a, ws_b = state["ws_a"], state["ws_b"]
    facts_by_id = {q["id"]: q.get("expected_facts", []) for q in dataset}

    client = TestClient(app)
    cases: list[dict] = []
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")

    for q in dataset:
        behavior = q["expected_behavior"]
        question = q["question"]

        if behavior == "deny":
            # A 的身份去开 B 的库：建会话这一步就该被 404 挡住
            status_code, _ = _open_conversation(
                client, ws_b["workspace_id"], ws_b["kb_id"], ws_a["user_id"]
            )
            cases.append(
                {
                    "id": q["id"],
                    "question": question,
                    "expected_behavior": behavior,
                    "http_status": status_code,
                    "run_status": None,
                    "citations": 0,
                    "document_hit": None,
                    "fact_hit": None,
                    "gate_reason": None,
                    "latency_ms": None,
                    "hit": status_code == 404,
                    "detail": "short_circuit_no_conversation",
                }
            )
            continue

        target = ws_a if q["workspace"] == "ws-a" else ws_b
        open_status, conversation = _open_conversation(
            client, target["workspace_id"], target["kb_id"], target["user_id"]
        )
        if open_status != 201:
            cases.append(
                {
                    "id": q["id"],
                    "question": question,
                    "expected_behavior": behavior,
                    "http_status": open_status,
                    "run_status": None,
                    "citations": 0,
                    "document_hit": None,
                    "fact_hit": None,
                    "gate_reason": None,
                    "latency_ms": None,
                    "hit": False,
                    "detail": "conversation_failed",
                }
            )
            continue

        http_status, body, latency = _ask(
            client,
            conversation["id"],
            target["user_id"],
            question,
        )
        run_status = body.get("status")
        message = body.get("message") or {}
        citations = message.get("citations") or []
        usage = body.get("usage") or {}
        gate_reason = usage.get("gate_reason")

        if behavior == "answer":
            gold = norm(q.get("gold_document", ""))
            document_hit = any(
                gold and gold in norm(c.get("document_name", "")) for c in citations
            )
            hit = False  # fact_hit 要等批量取正文后回填
            fact_hit = None
            abstraction = (message.get("content") or "")[:60]
        else:
            document_hit = None
            fact_hit = None
            hit = run_status == "abstained" and len(citations) == 0
            abstraction = (message.get("content") or "")[:60]

        cases.append(
            {
                "id": q["id"],
                "question": question,
                "expected_behavior": behavior,
                "http_status": http_status,
                "run_status": run_status,
                "citations": len(citations),
                "citation_chunk_ids": [
                    c.get("chunk_id") for c in citations if c.get("chunk_id")
                ],
                "document_hit": document_hit,
                "fact_hit": fact_hit,
                "gate_reason": gate_reason,
                "latency_ms": round(latency, 2),
                "hit": hit,
                "detail": abstraction,
            }
        )

    # 回填 answer 题的 fact_hit，并据此定终判
    contents = _load_chunk_contents(
        {cid for c in cases for cid in (c.get("citation_chunk_ids") or [])}
    )
    for case in cases:
        if case["expected_behavior"] != "answer" or case["run_status"] is None:
            continue
        text = "".join(contents.get(cid, "") for cid in case["citation_chunk_ids"])
        facts = facts_by_id.get(case["id"]) or []
        case["fact_hit"] = any(norm(f) in norm(text) for f in facts) if facts else False
        case["hit"] = (
            case["run_status"] == "completed"
            and case["citations"] > 0
            and bool(case["document_hit"])
            and bool(case["fact_hit"])
        )

    answer = [c for c in cases if c["expected_behavior"] == "answer"]
    abstain = [c for c in cases if c["expected_behavior"] == "abstain"]
    deny = [c for c in cases if c["expected_behavior"] == "deny"]
    latencies = [c["latency_ms"] for c in cases if c["latency_ms"] is not None]

    def rate(items: list[dict]) -> tuple[int, int, float]:
        passed = sum(1 for c in items if c["hit"])
        total = len(items)
        return passed, total, round(passed / total, 4) if total else 0.0

    answer_pass, answer_total, answer_rate = rate(answer)
    abstain_pass, abstain_total, abstain_rate = rate(abstain)
    deny_pass, deny_total, deny_rate = rate(deny)

    def ratio(items: list[dict], key: str) -> float:
        judged = [c for c in items if c[key] is not None]
        if not judged:
            return 0.0
        return round(sum(1 for c in judged if c[key]) / len(judged), 4)

    summary = {
        "n": len(cases),
        "answer_pass": answer_pass,
        "answer_total": answer_total,
        "answer_rate": answer_rate,
        "abstain_pass": abstain_pass,
        "abstain_total": abstain_total,
        "abstain_rate": abstain_rate,
        "deny_pass": deny_pass,
        "deny_total": deny_total,
        "deny_rate": deny_rate,
        "citation_coverage": round(
            sum(1 for c in answer if (c["citations"] or 0) > 0) / answer_total, 4
        )
        if answer_total
        else 0.0,
        "document_hit_rate": ratio(answer, "document_hit"),
        "fact_hit_rate": ratio(answer, "fact_hit"),
        "gate_reason_dist": dict(
            Counter(c["gate_reason"] for c in cases if c["gate_reason"])
        ),
        "run_status_dist": dict(Counter(c["run_status"] for c in cases)),
        "p50_ms": percentile(latencies, 0.50),
        "p95_ms": percentile(latencies, 0.95),
    }

    payload = {
        "meta": {
            "layer": "answer",
            "commit": _git_commit(),
            "dataset_sha256": _sha(DATASET.read_bytes()),
            "provider": _provider(),
            "retrieval_mode": os.environ.get("CHAT_RETRIEVAL_MODE", ""),
            "evidence_min_score": os.environ.get("EVIDENCE_MIN_SCORE", ""),
            "baseline": _baseline_stamp(),
            "started_at": started_at,
            "seed_state": str(STATE.relative_to(ROOT)),
        },
        "summary": summary,
        "cases": cases,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    print(f"[ok] 写入 {out_path}")
    return 0


def _provider() -> str:
    return (os.environ.get("CHAT_PROVIDER") or "stub").strip().lower()


def _baseline_stamp() -> dict:
    """把「这份结果属于哪个基线版本」写进 meta。

    动机：`meta.dataset_sha256` 只能说「我跑的是这版数据集」，说不出「这版
    数据集是不是基线冻结的那版」。两版哈希一比对才知道——这正是
    `eval/baseline.py` 干的事，这里只是把它的结论记进结果文件。

    读不到配置**不阻断评测**：门禁在 `python -m eval.baseline`，一次评测不该
    因为配置文件格式问题跑不完。失败就标 version=None，让这份结果自己声明
    「我不知道对的是哪版基线」，而不是假装对上了。
    """
    try:
        import baseline as baseline_mod

        cfg = baseline_mod.load()
    except Exception as exc:  # noqa: BLE001  # 任何读取失败都降级为「未知」
        return {"version": None, "reason": f"{type(exc).__name__}: {exc}"}

    actual = hashlib.sha256(DATASET.read_bytes()).hexdigest()
    return {
        "version": cfg.version,
        "commit": cfg.commit_short,
        "dataset_match": actual == cfg.dataset_sha256,
    }


def _git_commit() -> str:
    head = ROOT / ".git" / "HEAD"
    try:
        ref = head.read_text(encoding="utf-8").strip()
        if ref.startswith("ref: "):
            return (ROOT / ".git" / ref[5:]).read_text(encoding="utf-8").strip()[:12]
        return ref[:12]
    except OSError:
        return "unknown"


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out", default=Path("eval/results/day05_answer_stub.json"), type=Path
    )
    args = parser.parse_args()
    return run(args.out)


if __name__ == "__main__":
    raise SystemExit(main())
