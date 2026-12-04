"""Day03 评测数据 seed：建 ws-a/ws-b、用户、知识库，并导入三份语料。

用法：
    uv run python scripts/seed_eval.py
    uv run python scripts/seed_eval.py --force   # 清掉旧评测文档后重建

幂等策略：
- 工作区 / 用户 / 成员 / 知识库用固定 UUID + ON CONFLICT DO NOTHING；
- 文档每次导入会生成新 ID，所以默认检测到 seed_state.json 就退出；
  `--force` 会先按 B4 顺序清掉两个评测库下的文档，再重新导入。

为什么用 TestClient 而不是 curl：
- 不依赖 8000 端口是否在跑；
- 导入仍然走真实路由（鉴权、校验、切片、状态回写），不是直接写库。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
from pathlib import Path

import psycopg
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
# 直接运行 scripts/xxx.py 时，sys.path[0] 是 scripts/，需要把项目根加进来
sys.path.insert(0, str(ROOT))

import app.config  # 加载 .env
from app.auth.identity import issue_token
from app.main import app

CORPUS = ROOT / "eval" / "corpus"
STATE = ROOT / "eval" / "seed_state.json"

DSN = os.environ.get(
    "DATABASE_URL", "postgresql://postgres:pyknora123@localhost:5433/pyknora"
)

WS_A = "aaaaaaaa-0000-4000-8000-0000000000a1"
WS_B = "aaaaaaaa-0000-4000-8000-0000000000a2"
USER_A = "bbbbbbbb-0000-4000-8000-0000000000a1"
USER_B = "bbbbbbbb-0000-4000-8000-0000000000a2"
KB_A = "cccccccc-0000-4000-8000-0000000000a1"
KB_B = "cccccccc-0000-4000-8000-0000000000a2"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _setup(conn: psycopg.Connection) -> None:
    conn.execute(
        "INSERT INTO workspaces (id, name) VALUES (%s, %s), (%s, %s) "
        "ON CONFLICT (id) DO NOTHING",
        (WS_A, "评测工作区A", WS_B, "评测工作区B"),
    )
    conn.execute(
        "INSERT INTO users (id, external_subject) VALUES (%s, %s), (%s, %s) "
        "ON CONFLICT (id) DO NOTHING",
        (USER_A, "eval-a", USER_B, "eval-b"),
    )
    conn.execute(
        "INSERT INTO memberships (user_id, workspace_id, role) VALUES "
        "(%s, %s, %s), (%s, %s, %s) ON CONFLICT DO NOTHING",
        (USER_A, WS_A, "admin", USER_B, WS_B, "admin"),
    )
    conn.execute(
        "INSERT INTO knowledge_bases (id, workspace_id, name) VALUES "
        "(%s, %s, %s), (%s, %s, %s) ON CONFLICT (id) DO NOTHING",
        (KB_A, WS_A, "员工手册", KB_B, WS_B, "财务制度"),
    )


def _purge(conn: psycopg.Connection) -> None:
    """按 B4 顺序清掉两个评测库下的文档，供 --force 重跑。"""
    for kb in (KB_A, KB_B):
        conn.execute(
            "UPDATE documents SET current_version_id = NULL WHERE kb_id = %s::uuid",
            (kb,),
        )
        conn.execute(
            "DELETE FROM indexed_chunks WHERE document_version_id IN ("
            " SELECT id FROM document_versions WHERE document_id IN ("
            "  SELECT id FROM documents WHERE kb_id = %s::uuid))",
            (kb,),
        )
        conn.execute("DELETE FROM index_generations WHERE kb_id = %s::uuid", (kb,))
        # 入库任务记录外键指向版本，必须排在删版本之前（Day04）
        conn.execute(
            "DELETE FROM ingestion_jobs WHERE document_id IN "
            "(SELECT id FROM documents WHERE kb_id = %s::uuid)",
            (kb,),
        )
        conn.execute(
            "DELETE FROM document_versions WHERE document_id IN "
            "(SELECT id FROM documents WHERE kb_id = %s::uuid)",
            (kb,),
        )
        conn.execute("DELETE FROM documents WHERE kb_id = %s::uuid", (kb,))
        conn.execute(
            "UPDATE knowledge_bases SET active_generation_id = NULL WHERE id = %s::uuid",
            (kb,),
        )


def _upload(
    client: TestClient, headers: dict, wid: str, kid: str, filename: str, text: str
):
    r = client.post(
        f"/workspaces/{wid}/knowledge-bases/{kid}/documents",
        headers=headers,
        json={"filename": filename, "content": text, "source_type": "upload"},
    )
    assert r.status_code == 202, r.text
    return r.json()


def _add_version(client: TestClient, headers: dict, did: str, filename: str, text: str):
    r = client.post(
        f"/documents/{did}/versions",
        headers=headers,
        json={"filename": filename, "content": text, "source_type": "upload"},
    )
    assert r.status_code in (200, 202), r.text
    return r.json()


def seed(force: bool = False) -> int:
    if STATE.exists() and not force:
        print(f"[skip] {STATE} 已存在；需要重建请加 --force")
        return 0

    text_v1 = (CORPUS / "员工手册v1.md").read_text(encoding="utf-8")
    text_v2 = (CORPUS / "员工手册v2.md").read_text(encoding="utf-8")
    text_fin = (CORPUS / "基本财务管理制度.md").read_text(encoding="utf-8")

    with psycopg.connect(DSN, autocommit=True) as conn:
        _setup(conn)
        if force:
            _purge(conn)

    client = TestClient(app)
    headers_a = {"Authorization": f"Bearer {issue_token(USER_A)}"}
    headers_b = {"Authorization": f"Bearer {issue_token(USER_B)}"}

    # ws-a：v1 先导入，v2 作为新版本；文档名统一成 v2，供评测 title 匹配
    v1 = _upload(client, headers_a, WS_A, KB_A, "员工手册v1.md", text_v1)
    v2 = _add_version(client, headers_a, v1["document_id"], "员工手册v2.md", text_v2)
    with psycopg.connect(DSN, autocommit=True) as conn:
        conn.execute(
            "UPDATE documents SET logical_name = %s WHERE id = %s::uuid",
            ("员工手册v2.md", v1["document_id"]),
        )

    # ws-b：财务制度
    fin = _upload(client, headers_b, WS_B, KB_B, "基本财务管理制度.md", text_fin)

    state = {
        "ws_a": {"workspace_id": WS_A, "kb_id": KB_A, "user_id": USER_A},
        "ws_b": {"workspace_id": WS_B, "kb_id": KB_B, "user_id": USER_B},
        "documents": [
            {
                "name": "员工手册v2.md",
                "document_id": v1["document_id"],
                "version_id": v2["version_id"],
                "sha256": _sha(text_v2),
            },
            {
                "name": "基本财务管理制度.md",
                "document_id": fin["document_id"],
                "version_id": fin["version_id"],
                "sha256": _sha(text_fin),
            },
        ],
    }
    STATE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(f"[ok] seed 完成：{STATE}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--force", action="store_true", help="清掉旧评测文档后重建")
    args = parser.parse_args()
    return seed(force=args.force)


if __name__ == "__main__":
    raise SystemExit(main())
