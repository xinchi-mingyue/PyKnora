"""测试夹具（契约 C3，成员五维护）。

三个夹具：client / tokens / ids。

- `tokens` 里的值是**服务端签发的签名令牌**（契约 v0.3）：
  `issue_token()` 用 HMAC 对 `"{users.id}.{过期时间}"` 签名，`get_principal()` 验签后才得出身份。
  令牌由服务端签发，要用户 ID 请直接用 `ID[...]`，不要从令牌反解。
- `ids` 由 fixture 真正写进数据库，使用**固定 UUID + ON CONFLICT DO NOTHING**，
  可以重复执行、不需要每次清库。
- 前置条件：`docker compose up -d` 且已应用 `migrations/001_init.sql`。

数据结构（工作区 A=研发，B=财务）：

    wa / wb
      ├─ kb_a (wa) / kb_b (wb)
      │    ├─ doc_a (wa)  → ver_a
      │    ├─ doc_b (wb)  → ver_b
      │    └─ doc_deleted (wb, 已删除) → ver_deleted
      ├─ src_a / src_b / src_del
      ├─ gen_a (kb_a, active) / gen_b (kb_b, active)
      └─ chunk_a / chunk_b / chunk_deleted
"""

import hashlib
import os
from pathlib import Path

import psycopg
import pytest
from fastapi.testclient import TestClient

# Day04：入库任务默认在投递处同步执行，测试不需要 Redis 和 worker（契约 C7）。
# 必须在 import app 之前设：eager 与否在每次投递时读环境变量。
os.environ.setdefault("CELERY_TASK_ALWAYS_EAGER", "1")

# Day02 遗留 N4：测试默认不算向量——既不让几百条已有用例依赖本机 ollama 在不在，
# 也不让 .env 里的 EMBEDDING_ENABLED=1 改变它们的前提。
# 直接赋值而不是 setdefault：测试结果不该随开发者终端的环境变量变化。
# 需要"启用"的用例（tests/test_hybrid_retrieval.py）自己 monkeypatch，并注入向量、不发请求。
os.environ["EMBEDDING_ENABLED"] = "0"

from app.auth.identity import issue_token
from app.main import app

ROOT = Path(__file__).resolve().parent.parent

# 固定 UUID：便于在测试里直接引用，也让 fixture 可重复执行
ID = {
    # 工作区
    "wa": "11111111-1111-4111-8111-000000000001",
    "wb": "11111111-1111-4111-8111-000000000002",
    # 用户
    "user_a": "aaaa0000-0000-4000-8000-000000000001",
    "admin_a": "aaaa0000-0000-4000-8000-000000000002",
    "user_b": "bbbb0000-0000-4000-8000-000000000001",
    # 知识库（kb_target 是 AUTH-06 的删除靶子：一次性，删了也不伤共享夹具）
    "kb_a": "22222222-2222-4222-8222-000000000001",
    "kb_b": "22222222-2222-4222-8222-000000000002",
    "kb_target": "22222222-2222-4222-8222-000000000003",
    # 来源
    "src_a": "33333333-3333-4333-8333-000000000001",
    "src_b": "33333333-3333-4333-8333-000000000002",
    "src_del": "33333333-3333-4333-8333-000000000003",
    # 文档
    "doc_a": "44444444-4444-4444-8444-000000000001",
    "doc_b": "44444444-4444-4444-8444-000000000002",
    "doc_deleted": "44444444-4444-4444-8444-000000000003",
    # 文档版本
    "ver_a": "55555555-5555-4555-8555-000000000001",
    "ver_b": "55555555-5555-4555-8555-000000000002",
    "ver_deleted": "55555555-5555-4555-8555-000000000003",
    # 索引代次
    "gen_a": "66666666-6666-4666-8666-000000000001",
    "gen_b": "66666666-6666-4666-8666-000000000002",
    # 片段 / 引用
    "chunk_a": "77777777-7777-4777-8777-000000000001",
    "chunk_b": "77777777-7777-4777-8777-000000000002",
    "chunk_deleted": "77777777-7777-4777-8777-000000000003",
}

# 测试里用来断言"没有泄露"的唯一标记
SECRET_MARKER = "B工作区保密制度正文"

A_TEXT = "差旅报销制度：普通员工在一线城市出差，住宿报销上限为每天 500 元。"
B_TEXT = f"{SECRET_MARKER}：财务部专用制度，外部工作区不得读取。"


def _dsn() -> str:
    """读取 DATABASE_URL：优先环境变量，其次项目根目录的 .env。"""
    dsn = os.environ.get("DATABASE_URL")
    if dsn:
        return dsn
    env_path = ROOT / ".env"
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if line.startswith("DATABASE_URL="):
                return line.split("=", 1)[1].strip()
    raise RuntimeError("未找到 DATABASE_URL：请设置环境变量，或确认项目根目录存在 .env")


# 共享库防呆（2026-12-04 误写事故后加）：目标是共享库 `pyknora` 时，在收集用例之前就中止，
# 不让任何一条用例有机会连上去。放在 `_dsn()` 之后、任何夹具之前。
# 没有配置连接串时不在这里报错：那样的环境下用例自己会报，或按各自的规则跳过。
try:
    _TARGET_DSN = _dsn()
except RuntimeError:
    _TARGET_DSN = ""
if _TARGET_DSN:
    from tests.db_guard import assert_not_shared_db

    assert_not_shared_db(_TARGET_DSN)


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.fixture
def client() -> TestClient:
    """FastAPI 测试客户端。"""
    return TestClient(app)


@pytest.fixture(autouse=True)
def _isolated_storage(tmp_path_factory, monkeypatch):
    """把原文落盘目录指到临时目录。

    否则每跑一次测试都会往仓库 `storage/{wid}/{did}/{vid}/` 里堆文件，
    几十个用例下来很难分辨哪些是演示数据、哪些是测试垃圾。
    """
    from app.services import document_versions

    monkeypatch.setattr(
        document_versions, "STORAGE_ROOT", tmp_path_factory.mktemp("storage")
    )


@pytest.fixture
def tokens() -> dict[str, str]:
    """三个测试身份。

    值是 `issue_token()` 为数据库里真实存在的 users.id 签发的令牌（契约 v0.3）。
    令牌由服务端签发，要用户 ID 请直接用 `ID[...]`，不要从令牌反解。
    """
    return {
        "user_a": f"Bearer {issue_token(ID['user_a'])}",  # 工作区 A 的 contributor
        "admin_a": f"Bearer {issue_token(ID['admin_a'])}",  # 工作区 A 的 admin
        "user_b": f"Bearer {issue_token(ID['user_b'])}",  # 工作区 B 的 reader
    }


# ---------------------------------------------------------------- 造数据

_SEED_SQL = """
INSERT INTO workspaces (id, name) VALUES
    (%(wa)s, '工作区A-研发'),
    (%(wb)s, '工作区B-财务')
ON CONFLICT (id) DO NOTHING;

INSERT INTO users (id, external_subject) VALUES
    (%(user_a)s, 'user-a'),
    (%(admin_a)s, 'admin-a'),
    (%(user_b)s, 'user-b')
ON CONFLICT (id) DO NOTHING;

INSERT INTO memberships (user_id, workspace_id, role) VALUES
    (%(user_a)s,  %(wa)s, 'contributor'),
    (%(admin_a)s, %(wa)s, 'admin'),
    (%(user_b)s,  %(wb)s, 'reader')
ON CONFLICT (user_id, workspace_id) DO NOTHING;

INSERT INTO knowledge_bases (id, workspace_id, name, description) VALUES
    (%(kb_a)s, %(wa)s, '研发规范库', '工作区 A 的教学测试库'),
    (%(kb_b)s, %(wb)s, '财务制度库', '工作区 B 的教学测试库')
ON CONFLICT (id) DO NOTHING;

INSERT INTO sources (id, workspace_id, source_type, source_locator, imported_by, original_filename, mime_type) VALUES
    (%(src_a)s,   %(wa)s, 'upload', 'fixtures/workspace-a/travel_policy_v1.md', %(admin_a)s, 'travel_policy_v1.md', 'text/markdown'),
    (%(src_b)s,   %(wb)s, 'upload', 'fixtures/workspace-b/finance_secret.md',   %(user_b)s,  'finance_secret.md',   'text/markdown'),
    (%(src_del)s, %(wb)s, 'upload', 'fixtures/workspace-b/finance_secret.md',   %(user_b)s,  'finance_secret.md',   'text/markdown')
ON CONFLICT (id) DO NOTHING;

INSERT INTO documents (id, workspace_id, kb_id, logical_name) VALUES
    (%(doc_a)s,       %(wa)s, %(kb_a)s, '差旅报销制度'),
    (%(doc_b)s,       %(wb)s, %(kb_b)s, '财务管理制度'),
    (%(doc_deleted)s, %(wb)s, %(kb_b)s, '财务管理制度（已删除）')
ON CONFLICT (id) DO NOTHING;

-- 已删除文档：逻辑删除标记
UPDATE documents SET deleted_at = now()
 WHERE id = %(doc_deleted)s AND deleted_at IS NULL;

INSERT INTO document_versions (id, document_id, source_id, content_sha256, version_no, parse_status) VALUES
    (%(ver_a)s,       %(doc_a)s,       %(src_a)s,   %(hash_a)s,   1, 'ready'),
    (%(ver_b)s,       %(doc_b)s,       %(src_b)s,   %(hash_b)s,   1, 'ready'),
    (%(ver_deleted)s, %(doc_deleted)s, %(src_del)s, %(hash_del)s, 1, 'ready')
ON CONFLICT (id) DO NOTHING;

UPDATE documents SET current_version_id = %(ver_a)s WHERE id = %(doc_a)s AND current_version_id IS NULL;
UPDATE documents SET current_version_id = %(ver_b)s WHERE id = %(doc_b)s AND current_version_id IS NULL;
UPDATE documents SET current_version_id = %(ver_deleted)s WHERE id = %(doc_deleted)s AND current_version_id IS NULL;

INSERT INTO index_generations (id, kb_id, generation_no, config_fingerprint, status) VALUES
    (%(gen_a)s, %(kb_a)s, 1, 'cfg-g1', 'active'),
    (%(gen_b)s, %(kb_b)s, 1, 'cfg-g1', 'active')
ON CONFLICT (id) DO NOTHING;

UPDATE knowledge_bases SET active_generation_id = %(gen_a)s WHERE id = %(kb_a)s AND active_generation_id IS NULL;
UPDATE knowledge_bases SET active_generation_id = %(gen_b)s WHERE id = %(kb_b)s AND active_generation_id IS NULL;

INSERT INTO indexed_chunks (id, generation_id, document_version_id, chunk_no, content, source_position) VALUES
    (%(chunk_a)s,       %(gen_a)s, %(ver_a)s,       1, %(text_a)s, %(pos_a)s),
    (%(chunk_b)s,       %(gen_b)s, %(ver_b)s,       1, %(text_b)s, %(pos_b)s),
    (%(chunk_deleted)s, %(gen_b)s, %(ver_deleted)s, 1, %(text_b)s, %(pos_b)s)
ON CONFLICT (id) DO NOTHING;
"""


@pytest.fixture(scope="session")
def ids() -> dict[str, str]:
    """A/B 两个工作区的资源 ID。

    首次调用时写入数据库（幂等），返回可直接用于构造 URL 的 ID 字典。
    包含 `citation_b`（工作区 B 的片段）与 `deleted_citation`（已删除文档的片段），
    AUTH-08 / AUTH-10 依赖这两个。
    """
    params = dict(ID)
    params.update(
        hash_a=_sha(A_TEXT),
        hash_b=_sha(B_TEXT),
        hash_del=_sha(B_TEXT + "-deleted"),
        text_a=A_TEXT,
        text_b=B_TEXT,
        pos_a='{"char_start": 0, "char_end": 41, "section": "1. 住宿标准"}',
        pos_b='{"char_start": 0, "char_end": 40, "section": "1. 保密要求"}',
    )

    with psycopg.connect(_dsn(), autocommit=True) as conn, conn.cursor() as cur:
        # psycopg 3 不允许多条语句放在一次 execute 里，逐条执行
        for stmt in (s.strip() for s in _SEED_SQL.split(";")):
            if stmt:
                cur.execute(stmt, params)

    return {
        "wa": ID["wa"],
        "wb": ID["wb"],
        # 用户 ID：越权用例（如 AUTH-12）要在请求体里伪造 user_id，需要拿到真值
        "user_a": ID["user_a"],
        "admin_a": ID["admin_a"],
        "user_b": ID["user_b"],
        "kb_a": ID["kb_a"],
        "kb_b": ID["kb_b"],
        "kb_target": ID["kb_target"],
        "doc_a": ID["doc_a"],
        "doc_b": ID["doc_b"],
        "doc_deleted": ID["doc_deleted"],
        "ver_a": ID["ver_a"],
        "ver_b": ID["ver_b"],
        "chunk_a": ID["chunk_a"],
        "chunk_b": ID["chunk_b"],
        # 契约 C3 要求的两个引用（cid = chunk_id，见契约 §4 D1.1）
        "citation_b": ID["chunk_b"],
        "deleted_citation": ID["chunk_deleted"],
        "secret_marker": SECRET_MARKER,
    }
