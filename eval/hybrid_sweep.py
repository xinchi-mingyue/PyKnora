"""hybrid 权重扫描：向量这一路到底帮了多少（Day02 遗留 N4 的实测依据）。

run_eval 只能跑一组固定权重，这个脚本对同一批评测题逐组权重跑一遍，
并与 fusion（纯字面）对照，回答一个问题：**加上语义分之后，哪组题变好了、哪组变差了。**

评测集分两组，分开统计才有意义：
    原题组    Q01–Q25、Q31–Q40  用语料原词提问，字面匹配本来就够
    改写组    Q26–Q30、Q41–Q45  口语化改写，字面重合少，这才是语义检索该发挥的地方

用法（连哪个库由 DATABASE_URL 决定；需要 EMBEDDING_ENABLED=1 且片段已回填）：
    uv run python eval/hybrid_sweep.py --out eval/results/day05_hybrid_weight_sweep.json
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.config  # noqa: F401  # 导入即加载 .env
from app.repositories import indexing
from eval.run_eval import DATASET, STATE, norm, recall_at_k

WEIGHTS = (0.0, 0.1, 0.2, 0.3, 0.4, 0.5)
PARAPHRASED = {f"Q{n:02d}" for n in (*range(26, 31), *range(41, 46))}


def _hit(chunk, facts: list[str]) -> bool:
    return any(norm(f) in norm(chunk.content) for f in facts)


def evaluate(mode: str, w_lex: float, w_vec: float) -> dict:
    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    state = json.loads(STATE.read_text(encoding="utf-8"))
    groups = {
        "original": {"hit": 0, "total": 0, "top1": 0, "fail": []},
        "paraphrased": {"hit": 0, "total": 0, "top1": 0, "fail": []},
    }
    latencies: list[float] = []
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        for q in dataset:
            if q["expected_behavior"] != "answer" or not q.get("expected_facts"):
                continue
            target = state["ws_a"] if q["workspace"] == "ws-a" else state["ws_b"]
            scope = indexing.get_searchable_scope(conn, target["kb_id"])
            vids = [
                v
                for _, v, _ in indexing.list_searchable_documents(conn, target["kb_id"])
            ]
            started = time.perf_counter()
            chunks = indexing.search_chunks(
                conn,
                scope["active_generation_id"],
                vids,
                q["question"],
                5,
                mode=mode,
                hybrid_w_lex=w_lex,
                hybrid_w_vec=w_vec,
            )
            latencies.append((time.perf_counter() - started) * 1000)

            group = groups["paraphrased" if q["id"] in PARAPHRASED else "original"]
            group["total"] += 1
            group["hit"] += recall_at_k(
                [c.content for c in chunks], q["expected_facts"], 5
            )
            group["top1"] += sum(1 for c in chunks[:1] if _hit(c, q["expected_facts"]))
            if recall_at_k([c.content for c in chunks], q["expected_facts"], 5) < 1.0:
                group["fail"].append(q["id"])

    latencies.sort()
    return {
        "mode": mode,
        "w_lex": w_lex,
        "w_vec": w_vec,
        "recall_at_5": round(
            sum(g["hit"] for g in groups.values())
            / sum(g["total"] for g in groups.values()),
            4,
        ),
        "top1": sum(g["top1"] for g in groups.values()),
        "groups": {
            name: {
                "recall_at_5": round(g["hit"] / g["total"], 4) if g["total"] else None,
                "top1": g["top1"],
                "total": g["total"],
                "fail": g["fail"],
            }
            for name, g in groups.items()
        },
        "p50_ms_repository_only": round(latencies[len(latencies) // 2], 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out", default=Path("eval/results/day05_hybrid_weight_sweep.json"), type=Path
    )
    args = parser.parse_args()

    from app.services import embedding

    if not embedding.is_enabled():
        print(
            "需要 EMBEDDING_ENABLED=1，且库里的片段已用 scripts/backfill_embeddings.py 回填"
        )
        return 2

    rows = [evaluate("fusion", 1.0, 0.0)]
    rows += [evaluate("hybrid", 1.0 - w, w) for w in WEIGHTS]
    for row in rows:
        print(
            f"{row['mode']:7s} w_vec={row['w_vec']:.1f}  recall={row['recall_at_5']:.4f}  "
            f"top1={row['top1']:2d}  原题组={row['groups']['original']['recall_at_5']}  "
            f"改写组={row['groups']['paraphrased']['recall_at_5']}  "
            f"p50={row['p50_ms_repository_only']}ms"
        )
    payload = {
        "meta": {
            "model": embedding.model_name(),
            "weights": list(WEIGHTS),
            "paraphrased_ids": sorted(PARAPHRASED),
            "note": "p50 只计仓储层 SQL 与查询向量化的耗时，不含 HTTP；"
            "fusion 行不含向量化，hybrid 行含一次本机 ollama 调用",
        },
        "rows": rows,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[ok] 写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
