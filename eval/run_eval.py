"""Day03 检索层评测（seed / run）。

当前范围（骨架）：
- 只评测检索层：answer 题看 top-5 是否覆盖 expected_facts；deny 看 404；abstain 看是否无命中。
- 问答层（证据门控/引用）由成员四接入后，再在同一 cases 结构上扩展。
- `--mode` 支持 keyword / keyword_terms / trgm / fusion，三种都走真实检索路径。

用法：
    uv run python eval/run_eval.py seed
    uv run python eval/run_eval.py run --mode keyword --out eval/results/baseline_keyword.json
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import unicodedata
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from fastapi.testclient import TestClient

from app.auth.identity import issue_token
from app.main import app

STATE = ROOT / "eval" / "seed_state.json"
DATASET = ROOT / "eval" / "rag_eval_set.json"


def norm(text: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text or ""))


def recall_at_k(snippets: list[str], facts: list[str], k: int = 5) -> float | None:
    """多事实题：top-k 覆盖的事实数 / 事实总数；无事实返回 None。"""
    if not facts:
        return None
    top = [norm(s) for s in snippets[:k]]
    found = sum(1 for f in facts if any(norm(f) in t for t in top))
    return found / len(facts)


def precision_at_k(relevant: list[bool], k: int = 5) -> float:
    selected = relevant[:k]
    if not selected:
        return 0.0
    return sum(1 for flag in selected if flag) / len(selected)


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * p) - 1)
    return round(ordered[index], 2)


def _headers(user_id: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_token(user_id)}"}


def _search(
    client: TestClient,
    wid: str,
    kid: str,
    user_id: str,
    query: str,
    mode: str = "keyword",
) -> tuple[int, list[dict], float]:
    started = time.perf_counter()
    response = client.post(
        f"/workspaces/{wid}/knowledge-bases/{kid}/search",
        headers=_headers(user_id),
        json={"query": query, "top_k": 5, "mode": mode},
    )
    elapsed = (time.perf_counter() - started) * 1000
    items = response.json().get("items", []) if response.status_code == 200 else []
    return response.status_code, items, elapsed


def run(mode: str, out_path: Path) -> int:
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    state = json.loads(STATE.read_text(encoding="utf-8"))
    ws_a, ws_b = state["ws_a"], state["ws_b"]

    client = TestClient(app)
    cases: list[dict] = []
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")

    for q in dataset:
        behavior = q["expected_behavior"]
        target = ws_a if q["workspace"] == "ws-a" else ws_b
        if behavior == "deny":
            # A 的凭证请求 B 的 kb
            status, items, latency = _search(
                client,
                ws_b["workspace_id"],
                ws_b["kb_id"],
                ws_a["user_id"],
                q["question"],
                mode=mode,
            )
            passed = status == 404
            snippets = []
            relevant: list[bool] = []
        else:
            status, items, latency = _search(
                client,
                target["workspace_id"],
                target["kb_id"],
                target["user_id"],
                q["question"],
                mode=mode,
            )
            snippets = [item.get("snippet", "") for item in items]
            gold_doc = q.get("gold_document", "")
            facts = q.get("expected_facts", [])
            if behavior == "answer":
                passed = recall_at_k(snippets, facts) == 1.0 if facts else False
                relevant = [
                    norm(gold_doc) in norm(item.get("document_name", ""))
                    and any(norm(f) in norm(item.get("snippet", "")) for f in facts)
                    for item in items
                ]
            else:  # abstain（检索层：无命中即视为拒答可通过）
                passed = len(items) == 0
                relevant = []

        cases.append(
            {
                "id": q["id"],
                "question": q["question"],
                "expected_behavior": behavior,
                "status": status,
                "retrieved": [
                    {
                        "chunk_id": item.get("chunk_id"),
                        "document_name": item.get("document_name"),
                        "score": item.get("score"),
                    }
                    for item in items
                ],
                "hit": passed,
                "latency_ms": round(latency, 2),
                "_snippets": snippets,
                "_relevant": relevant,
            }
        )

    answer_cases = [c for c in cases if c["expected_behavior"] == "answer"]
    recalls = [
        recall_at_k(
            c["_snippets"],
            next(q["expected_facts"] for q in dataset if q["id"] == c["id"]),
        )
        for c in answer_cases
    ]
    recalls = [r for r in recalls if r is not None]
    precision = [precision_at_k(c["_relevant"]) for c in answer_cases if c["_relevant"]]
    deny = [c for c in cases if c["expected_behavior"] == "deny"]
    abstain = [c for c in cases if c["expected_behavior"] == "abstain"]
    latencies = [c["latency_ms"] for c in cases]

    summary = {
        "n": len(cases),
        "recall_at_5": round(sum(recalls) / len(recalls), 4) if recalls else 0.0,
        "precision_at_5": round(sum(precision) / len(precision), 4)
        if precision
        else 0.0,
        "deny_pass": sum(1 for c in deny if c["hit"]),
        "deny_total": len(deny),
        "abstain_pass": sum(1 for c in abstain if c["hit"]),
        "abstain_total": len(abstain),
        "p50_ms": percentile(latencies, 0.50),
        "p95_ms": percentile(latencies, 0.95),
    }

    for case in cases:
        case.pop("_snippets", None)
        case.pop("_relevant", None)

    payload = {
        "meta": {
            "commit": _git_commit(),
            "dataset_sha256": _sha(DATASET.read_bytes()),
            "mode": mode,
            "mode_requested": mode,
            "top_k": 5,
            "started_at": started_at,
            "duration_s": None,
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
    import hashlib

    return hashlib.sha256(data).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("seed", help="调用 scripts/seed_eval.py 建评测数据")

    run_parser = sub.add_parser("run", help="跑一遍评测")
    run_parser.add_argument(
        "--mode",
        default="keyword",
        choices=["keyword", "keyword_terms", "trgm", "fusion", "hybrid"],
    )
    run_parser.add_argument(
        "--out", default="eval/results/baseline_keyword.json", type=Path
    )

    args = parser.parse_args()
    if args.command == "seed":
        import seed_eval

        return seed_eval.seed(force=False)
    return run(args.mode, args.out)


if __name__ == "__main__":
    raise SystemExit(main())
