"""SAFE-03 探针：向量相似度能不能把"该拒答的问题"和"该回答的问题"分开。

为什么要先测再决定：
    语义判别器的设想是"问题与证据的向量相似度太低就拒答"。但相似度到底分不分得开，
    在这套语料和这个模型上没人量过——不量就定阈值，等于拍脑袋。
    （同样的教训来自 hybrid：想当然以为语义有帮助，实测没有。）

测什么：
    对每道题，按问答链路的同一套检索（fusion，top 5）取出证据，计算
      - 现有规则门控的结论（放行 / 拒答）
      - top-1 的字面分
      - 问题与各条证据的最大余弦相似度
    分三组看分布：回答题、拒答题、口语化改写。

怎么读结果：
    如果"拒答组的最大相似度"明显低于"回答组的最小相似度"，中间就有可用的阈值；
    如果两组数值交织在一起，这个模型就不足以做判别，应当如实登记而不是硬定一条线。

用法（连哪个库由 DATABASE_URL 决定；需要 EMBEDDING_ENABLED=1 且片段已回填）：
    uv run python eval/semantic_gate_probe.py --out eval/results/day05_semantic_gate_probe.json
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app.config  # noqa: F401  # 导入即加载 .env
from app.repositories import indexing
from app.services import embedding, evidence

DATASET = ROOT / "eval" / "rag_eval_set.json"
STATE = ROOT / "eval" / "seed_state.json"
TOP_K = 5

# Day04 实测发现会绕过门控的两条口语化改写（docs/Day04/00-硬门槛自查.md §2）
PARAPHRASES = [
    {"id": "R31", "question": "公司有没有免费班车？", "of": "Q31"},
    {"id": "R32", "question": "公司员工食堂的餐补标准是多少？", "of": "Q32"},
]


def cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    return dot / (na * nb) if na and nb else 0.0


def probe(conn, question: str, workspace_key: str, state: dict) -> dict:
    target = state["ws_a"] if workspace_key == "ws-a" else state["ws_b"]
    scope = indexing.get_searchable_scope(conn, target["kb_id"])
    version_ids = [
        v for _, v, _ in indexing.list_searchable_documents(conn, target["kb_id"])
    ]
    chunks = indexing.search_chunks(
        conn, scope["active_generation_id"], version_ids, question, TOP_K, mode="fusion"
    )
    question_vector = embedding.embed_query(question)
    rows: list[tuple[float, float, str]] = []
    with conn.cursor() as cur:
        for chunk in chunks:
            cur.execute(
                "SELECT embedding <=> %s::vector FROM indexed_chunks WHERE id = %s::uuid",
                (
                    "[" + ",".join(repr(float(x)) for x in question_vector) + "]",
                    chunk.id,
                )
                if question_vector
                else ("[0]", chunk.id),
            )
            row = cur.fetchone()
            distance = float(row[0]) if row and row[0] is not None else None
            rows.append(
                (
                    chunk.score,
                    1 - distance if distance is not None else None,
                    chunk.content,
                )
            )

    hits = [
        {"content": content, "score": score, "workspace_id": target["workspace_id"]}
        for score, _, content in rows
    ]
    decision = evidence.gate(hits, question)
    similarities = [sim for _, sim, _ in rows if sim is not None]
    return {
        "rule_gate": "ALLOW" if decision.allowed else f"REJECT({decision.reason})",
        "top1_lexical": round(rows[0][0], 4)
        if rows and rows[0][0] is not None
        else None,
        "max_cosine": round(max(similarities), 4) if similarities else None,
        "top1_cosine": round(rows[0][1], 4)
        if rows and rows[0][1] is not None
        else None,
        "top1_snippet": rows[0][2][:26] if rows else "",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--out", default=Path("eval/results/day05_semantic_gate_probe.json"), type=Path
    )
    args = parser.parse_args()

    if not embedding.is_enabled():
        print(
            "需要 EMBEDDING_ENABLED=1，且库里的片段已用 scripts/backfill_embeddings.py 回填"
        )
        return 2

    dataset = json.loads(DATASET.read_text(encoding="utf-8"))
    state = json.loads(STATE.read_text(encoding="utf-8"))
    questions = [
        {
            "id": q["id"],
            "question": q["question"],
            "workspace": q["workspace"],
            "group": "answer" if q["expected_behavior"] == "answer" else "abstain",
        }
        for q in dataset
        if q["expected_behavior"] in ("answer", "abstain")
    ]
    questions += [
        {**p, "workspace": "ws-a", "group": "paraphrase"} for p in PARAPHRASES
    ]

    rows: list[dict] = []
    with psycopg.connect(os.environ["DATABASE_URL"]) as conn:
        for q in questions:
            result = probe(conn, q["question"], q["workspace"], state)
            rows.append(
                {
                    "id": q["id"],
                    "group": q["group"],
                    "question": q["question"],
                    **result,
                }
            )

    def stats(group: str, key: str) -> str:
        values = sorted(
            r[key] for r in rows if r["group"] == group and r[key] is not None
        )
        if not values:
            return "—"
        return f"min {values[0]:.4f} / 中位 {values[len(values) // 2]:.4f} / max {values[-1]:.4f}"

    print(f"模型：{embedding.model_name()}  题数：{len(rows)}\n")
    print("按最大余弦相似度从低到高（看两组是否交织）：")
    for r in sorted(
        rows, key=lambda r: r["max_cosine"] if r["max_cosine"] is not None else 9
    ):
        print(
            f"  {r['max_cosine']:.4f}  {r['group']:10s} {r['id']:4s} "
            f"规则={r['rule_gate']:28s} {r['question'][:22]}"
        )
    print()
    for group, label in (
        ("answer", "回答题"),
        ("abstain", "拒答题"),
        ("paraphrase", "改写"),
    ):
        print(f"{label}：最大相似度  {stats(group, 'max_cosine')}")
    print()
    wrongly_allowed = [
        r["id"] for r in rows if r["group"] != "answer" and r["rule_gate"] == "ALLOW"
    ]
    print(f"现有规则门控误放行：{wrongly_allowed or '无'}")

    args.out.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "meta": {
            "model": embedding.model_name(),
            "retrieval": "fusion",
            "top_k": TOP_K,
        },
        "rows": rows,
    }
    args.out.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[ok] 写入 {args.out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
