"""Day04 入库任务接口（契约 C4）。

覆盖：
- 鉴权：无令牌 401；读操作非成员 404；写操作非成员/角色不够 403（SEC-02）；
- GET：字段齐全，跨工作区不泄露；
- retry：failed 会重投且 attempt_count+1；活跃未超时与 ready 幂等返回、不重投；
  卡死（updated_at 超过 10 分钟）会重投；投递失败 → 503 且任务置 failed。

任务行与版本行直接用 SQL 造，不走上传接口——上传改走异步入库是 M5-2 的事，
本文件只测 jobs 两条接口，避免和 Celery 的落地顺序耦合。

注意：测试库在一次 pytest 运行内是共享的，夹具用固定 ID + ON CONFLICT 幂等。
`ingestion_jobs` 有 `(document_id, document_version_id)` 唯一键，所以每个用例
必须用**新的版本行**，不能共用 `ver_a`。
"""

import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from tests.conftest import ID, _dsn

# 本文件造的行，逐测清理：测试库在一次运行内共享，残留的 job 会挡住别的用例
# 删除 document_versions（外键），残留的 pending 版本会排到"版本列表第一条"。
_CREATED_JOBS: list[str] = []
_CREATED_VERSIONS: list[str] = []


@pytest.fixture(autouse=True)
def _clean_ingestion_rows():
    yield
    with psycopg.connect(_dsn(), autocommit=True) as conn, conn.cursor() as cur:
        if _CREATED_JOBS:
            cur.execute(
                "DELETE FROM ingestion_jobs WHERE id::text = ANY(%s)",
                (list(_CREATED_JOBS),),
            )
        if _CREATED_VERSIONS:
            cur.execute(
                "DELETE FROM document_versions WHERE id::text = ANY(%s)",
                (list(_CREATED_VERSIONS),),
            )
    _CREATED_JOBS.clear()
    _CREATED_VERSIONS.clear()


def _headers(tokens: dict[str, str], key: str = "user_a") -> dict[str, str]:
    return {"Authorization": tokens[key]}


def _new_version(ids: dict[str, str], *, document_id: str | None = None) -> str:
    """给指定文档插一条全新版本行，返回 version_id。

    为什么需要它：ingestion_jobs 的唯一键含 document_version_id，
    共用夹具里的 ver_a 会让第二个用例撞唯一键。
    """
    version_id = str(uuid.uuid4())
    with psycopg.connect(_dsn(), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO document_versions
                   (id, document_id, source_id, content_sha256, version_no, parse_status)
            SELECT %s, %s, %s, %s,
                   coalesce(max(version_no), 0) + 1, 'pending'
              FROM document_versions WHERE document_id = %s::uuid
            """,
            (
                version_id,
                document_id or ids["doc_a"],
                ID["src_a"],
                uuid.uuid4().hex + uuid.uuid4().hex,
                document_id or ids["doc_a"],
            ),
        )
    _CREATED_VERSIONS.append(version_id)
    return version_id


def _insert_job(
    ids: dict[str, str],
    *,
    status: str = "queued",
    age_minutes: int = 0,
    workspace_id: str | None = None,
    document_id: str | None = None,
    version_id: str | None = None,
) -> str:
    """造一条任务行。age_minutes > 0 时把 updated_at 往回拨，模拟卡死。"""
    job_id = str(uuid.uuid4())
    version_id = version_id or _new_version(ids, document_id=document_id)
    updated_at = datetime.now(UTC) - timedelta(minutes=age_minutes)
    with psycopg.connect(_dsn(), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO ingestion_jobs
                   (id, workspace_id, document_id, document_version_id,
                    status, error_code, error_message, updated_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                job_id,
                workspace_id or ids["wa"],
                document_id or ids["doc_a"],
                version_id,
                status,
                "parse_error" if status == "failed" else None,
                "PDF 解析失败" if status == "failed" else None,
                updated_at,
            ),
        )
    _CREATED_JOBS.append(job_id)
    return job_id


def _job_row(job_id: str) -> dict:
    with psycopg.connect(_dsn(), autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            "SELECT status, attempt_count, error_code FROM ingestion_jobs "
            "WHERE id::text = %s",
            (job_id,),
        )
        status, attempts, code = cur.fetchone()
    return {"status": status, "attempt_count": attempts, "error_code": code}


def _noop_enqueue(monkeypatch) -> list[dict]:
    """替身投递：记录调用参数，不碰 Celery。"""
    calls: list[dict] = []
    monkeypatch.setattr(
        "app.services.ingestion_service._enqueue",
        lambda job: calls.append(job),
    )
    return calls


# ---------------------------------------------------------------- 鉴权


def test_jobs_requires_token(client, ids):
    job_id = _insert_job(ids)
    assert client.get(f"/jobs/{job_id}").status_code == 401
    assert client.post(f"/jobs/{job_id}/retry").status_code == 401


def test_get_job_unknown_is_404(client, tokens):
    r = client.get(f"/jobs/{uuid.uuid4()}", headers=_headers(tokens))
    assert r.status_code == 404
    assert r.json()["code"] == "not_found"


def test_get_job_across_workspace_is_404(client, tokens, ids):
    """user_a 不是工作区 B 的成员：读操作统一 404，不回显归属。"""
    version_id = _new_version(ids, document_id=ids["doc_b"])
    job_id = _insert_job(
        ids,
        workspace_id=ids["wb"],
        document_id=ids["doc_b"],
        version_id=version_id,
    )
    r = client.get(f"/jobs/{job_id}", headers=_headers(tokens))
    assert r.status_code == 404
    assert "workspace_id" not in r.text


def test_retry_across_workspace_is_403(client, tokens, ids, monkeypatch):
    """写操作非成员 → 403（SEC-02 的写分支）。"""
    calls = _noop_enqueue(monkeypatch)
    version_id = _new_version(ids, document_id=ids["doc_b"])
    job_id = _insert_job(
        ids,
        status="failed",
        workspace_id=ids["wb"],
        document_id=ids["doc_b"],
        version_id=version_id,
    )
    r = client.post(f"/jobs/{job_id}/retry", headers=_headers(tokens))
    assert r.status_code == 403
    assert r.json()["code"] == "forbidden"
    assert calls == []
    assert _job_row(job_id)["status"] == "failed"


def test_retry_reader_role_is_403(client, tokens, ids, monkeypatch):
    """user_b 在工作区 B 是 reader：document:write 不够，403。"""
    calls = _noop_enqueue(monkeypatch)
    version_id = _new_version(ids, document_id=ids["doc_b"])
    job_id = _insert_job(
        ids,
        status="failed",
        workspace_id=ids["wb"],
        document_id=ids["doc_b"],
        version_id=version_id,
    )
    r = client.post(f"/jobs/{job_id}/retry", headers=_headers(tokens, "user_b"))
    assert r.status_code == 403
    assert calls == []


# ---------------------------------------------------------------- 查询


def test_get_job_returns_contract_fields(client, tokens, ids):
    job_id = _insert_job(ids, status="running")
    r = client.get(f"/jobs/{job_id}", headers=_headers(tokens))
    assert r.status_code == 200, r.text
    body = r.json()
    expected = {
        "job_id",
        "workspace_id",
        "document_id",
        "document_version_id",
        "status",
        "attempt_count",
        "error_code",
        "error_message",
        "created_at",
        "updated_at",
    }
    assert set(body) == expected
    assert body["job_id"] == job_id
    assert body["status"] == "running"
    assert body["attempt_count"] == 0


# ---------------------------------------------------------------- 重投


def test_retry_failed_job_reenqueues(client, tokens, ids, monkeypatch):
    calls = _noop_enqueue(monkeypatch)
    job_id = _insert_job(ids, status="failed")

    r = client.post(f"/jobs/{job_id}/retry", headers=_headers(tokens))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "queued"
    assert body["attempt_count"] == 1
    assert body["error_code"] is None
    assert len(calls) == 1
    assert calls[0]["job_id"] == job_id
    assert _job_row(job_id)["status"] == "queued"


def test_retry_active_job_is_idempotent(client, tokens, ids, monkeypatch):
    """刚入队的任务重复点重试：200 返回当前状态，不重投（契约 C4）。"""
    calls = _noop_enqueue(monkeypatch)
    job_id = _insert_job(ids, status="queued", age_minutes=0)

    r = client.post(f"/jobs/{job_id}/retry", headers=_headers(tokens))
    assert r.status_code == 200
    assert r.json()["status"] == "queued"
    assert calls == []
    assert _job_row(job_id)["attempt_count"] == 0


def test_retry_ready_job_is_idempotent(client, tokens, ids, monkeypatch):
    calls = _noop_enqueue(monkeypatch)
    job_id = _insert_job(ids, status="ready")

    r = client.post(f"/jobs/{job_id}/retry", headers=_headers(tokens))
    assert r.status_code == 200
    assert r.json()["status"] == "ready"
    assert calls == []


def test_retry_stuck_job_reenqueues(client, tokens, ids, monkeypatch):
    """queued 超过 10 分钟没动 = 消息可能丢了，允许重投（方案 B）。"""
    calls = _noop_enqueue(monkeypatch)
    job_id = _insert_job(ids, status="queued", age_minutes=11)

    r = client.post(f"/jobs/{job_id}/retry", headers=_headers(tokens))
    assert r.status_code == 200
    assert r.json()["attempt_count"] == 1
    assert len(calls) == 1


def test_retry_enqueue_failure_returns_503_and_marks_failed(
    client, tokens, ids, monkeypatch
):
    """broker 不可用时不能假装成功：503 + 任务置 failed + 原因可见。"""
    job_id = _insert_job(ids, status="failed")

    def boom(job):
        raise ConnectionError("redis down")

    monkeypatch.setattr("app.services.ingestion_service._enqueue", boom)

    r = client.post(f"/jobs/{job_id}/retry", headers=_headers(tokens))
    assert r.status_code == 503
    assert r.json()["code"] == "dependency_unavailable"
    row = _job_row(job_id)
    assert row["status"] == "failed"
    assert row["error_code"] == "dependency_unavailable"


def test_retry_only_touches_the_requested_job(client, tokens, ids, monkeypatch):
    """重投只能碰自己那一条，不能顺手把同库另一个文档的任务也改了。"""
    calls = _noop_enqueue(monkeypatch)
    first = _insert_job(ids, status="failed")
    second = _insert_job(ids, status="failed")

    r = client.post(f"/jobs/{first}/retry", headers=_headers(tokens))
    assert r.status_code == 200
    assert len(calls) == 1
    assert calls[0]["job_id"] == first
    assert _job_row(second)["attempt_count"] == 0
