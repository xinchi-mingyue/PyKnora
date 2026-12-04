"""Day04 异步入库（契约 C3 / C5 / C6）。

测试默认 `CELERY_TASK_ALWAYS_EAGER=1`（conftest 在 import app 之前设），
任务在投递处同步执行，不需要 Redis 和 worker——这正是 16:00 降级方案的形态。
真实 worker 的端到端用例见文件末尾，受 `TEST_REDIS=1` 门控。

覆盖：
- 上传响应带 job_id，job 与版本同步到 ready；同内容重复上传 job_id 为 None
- 加新版本同样走 job
- 重复投递同一版本 → "reused"，片段数不变
- broker 不可用 → 503，版本与 job 置 failed；恢复后 retry → ready
- 确定性失败（原文文件缺失）→ failed + error_code，不往上抛
- G4 重试成功后 job 跟着置 ready
- 删除文档不会被执行外键挡住
"""

import os
import shutil
import time
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from app.services import document_versions
from tests.conftest import _dsn

# ------------------------------------------------------------------ 工具


def _headers(tokens: dict[str, str], key: str = "admin_a") -> dict[str, str]:
    return {"Authorization": tokens[key]}


def _create_kb(client, tokens, ids) -> dict:
    response = client.post(
        f"/workspaces/{ids['wa']}/knowledge-bases",
        json={"name": f"入库测试库-{uuid4().hex[:8]}", "description": "Day04"},
        headers=_headers(tokens),
    )
    assert response.status_code == 201, response.text
    return response.json()


def _upload(client, tokens, kb: dict, content: str) -> dict:
    response = client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        json={
            "filename": f"入库制度-{uuid4().hex[:8]}.md",
            "content": content,
            "source_type": "upload",
        },
        headers=_headers(tokens),
    )
    assert response.status_code == 202, response.text
    return response.json()


def _db(sql: str, params: tuple = ()) -> list[tuple]:
    with psycopg.connect(_dsn(), autocommit=True) as conn:
        cursor = conn.execute(sql, params)
        return cursor.fetchall() if cursor.description else []


def _job(job_id: str) -> tuple[str, int, str | None]:
    return _db(
        "SELECT status, attempt_count, error_code FROM ingestion_jobs "
        "WHERE id::text = %s",
        (job_id,),
    )[0]


def _version_status(version_id: str) -> str:
    return _db(
        "SELECT parse_status FROM document_versions WHERE id::text = %s", (version_id,)
    )[0][0]


def _count_chunks(version_id: str) -> int:
    return _db(
        "SELECT count(*) FROM indexed_chunks WHERE document_version_id::text = %s",
        (version_id,),
    )[0][0]


# ------------------------------------------------------------------ 上传路径


def test_upload_returns_job_id_and_finishes_ready(client, tokens, ids):
    """eager 模式下响应里已是终态；job 与版本状态一致。"""
    kb = _create_kb(client, tokens, ids)

    uploaded = _upload(client, tokens, kb, "报销制度正文，每月 15 日发薪。")

    assert uploaded["status"] == "ready"
    assert uploaded["job_id"]
    status, attempts, error_code = _job(uploaded["job_id"])
    assert (status, attempts, error_code) == ("ready", 0, None)
    assert _version_status(uploaded["version_id"]) == "ready"
    assert _count_chunks(uploaded["version_id"]) > 0


def test_job_is_queryable_through_api(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    uploaded = _upload(client, tokens, kb, "报销制度正文，住宿上限每天 500 元。")

    r = client.get(f"/jobs/{uploaded['job_id']}", headers=_headers(tokens))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ready"
    assert body["document_id"] == uploaded["document_id"]
    assert body["document_version_id"] == uploaded["version_id"]


def test_adding_same_content_again_is_unchanged_and_has_no_job(client, tokens, ids):
    """给已有文档加版本时内容没变：不建版本、不建 job（契约 C3）。"""
    kb = _create_kb(client, tokens, ids)
    content = "完全相同的制度正文，不应重复建版本。"
    first = _upload(client, tokens, kb, content)

    r = client.post(
        f"/documents/{first['document_id']}/versions",
        json={
            "filename": f"制度-{uuid4().hex[:8]}.md",
            "content": content,
            "source_type": "upload",
        },
        headers=_headers(tokens),
    )
    assert r.status_code == 200, r.text  # unchanged 走 200，created 才是 202
    second = r.json()

    assert second["result"] == "unchanged"
    assert second["job_id"] is None
    assert (
        _db(
            "SELECT count(*) FROM ingestion_jobs WHERE document_id::text = %s",
            (first["document_id"],),
        )[0][0]
        == 1
    )


def test_add_version_creates_its_own_job(client, tokens, ids):
    kb = _create_kb(client, tokens, ids)
    first = _upload(client, tokens, kb, "第一版制度正文，发薪日 15 日。")

    r = client.post(
        f"/documents/{first['document_id']}/versions",
        json={
            "filename": f"制度v2-{uuid4().hex[:8]}.md",
            "content": "第二版制度正文，发薪日改为 20 日。",
            "source_type": "upload",
        },
        headers=_headers(tokens),
    )
    assert r.status_code == 202, r.text
    second = r.json()

    assert second["result"] == "created"
    assert second["job_id"] and second["job_id"] != first["job_id"]
    assert _job(second["job_id"])[0] == "ready"
    assert _version_status(second["version_id"]) == "ready"


# ------------------------------------------------------------------ 幂等


def test_duplicate_delivery_is_reused(client, tokens, ids):
    """broker 是 at-least-once：同一条消息送达两次不能建出两份片段。"""
    from app.services import ingestion_service

    kb = _create_kb(client, tokens, ids)
    uploaded = _upload(client, tokens, kb, "幂等验证正文，年假 10 天。")
    before = _count_chunks(uploaded["version_id"])

    result = ingestion_service.run_ingestion(
        workspace_id=kb["workspace_id"],
        document_id=uploaded["document_id"],
        document_version_id=uploaded["version_id"],
    )

    assert result == "reused"
    assert _count_chunks(uploaded["version_id"]) == before


def test_retry_endpoint_after_transient_failure_recovers(client, tokens, ids):
    """job 置 failed 后走真实 retry：eager 下同步跑完，回到 ready。"""
    kb = _create_kb(client, tokens, ids)
    uploaded = _upload(client, tokens, kb, "重试验证正文，病假需提供证明。")
    _db(
        "UPDATE ingestion_jobs SET status='failed', error_code='indexing_failed', "
        "error_message='模拟上一轮失败' WHERE id::text = %s",
        (uploaded["job_id"],),
    )

    r = client.post(f"/jobs/{uploaded['job_id']}/retry", headers=_headers(tokens))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ready"
    assert r.json()["attempt_count"] == 1
    assert r.json()["error_code"] is None


# ------------------------------------------------------------------ 故障


def test_broker_down_returns_503_and_marks_failed(client, tokens, ids, monkeypatch):
    """队列不可用不能假装成功：503，版本与 job 都 failed，原因可见。"""
    from app.services import ingestion_service

    kb = _create_kb(client, tokens, ids)

    def boom(job):
        raise ConnectionError("redis down")

    real_enqueue = ingestion_service._enqueue
    monkeypatch.setattr(ingestion_service, "_enqueue", boom)
    r = client.post(
        f"/workspaces/{kb['workspace_id']}/knowledge-bases/{kb['id']}/documents",
        json={
            "filename": f"队列故障-{uuid4().hex[:8]}.md",
            "content": "队列故障验证正文。",
            "source_type": "upload",
        },
        headers=_headers(tokens),
    )
    assert r.status_code == 503, r.text
    assert r.json()["code"] == "dependency_unavailable"
    # 只还原这一个函数。不能用 monkeypatch.undo()——它会连夹具对原文目录的
    # 重定向一起撤掉，重试时就找不到刚上传的原文
    monkeypatch.setattr(ingestion_service, "_enqueue", real_enqueue)

    version_id = _db(
        "SELECT document_version_id::text FROM ingestion_jobs "
        "JOIN documents ON documents.id = ingestion_jobs.document_id "
        "JOIN knowledge_bases ON knowledge_bases.id = documents.kb_id "
        "WHERE knowledge_bases.id::text = %s",
        (kb["id"],),
    )[0][0]
    assert _db(
        "SELECT status, error_code FROM ingestion_jobs WHERE document_version_id::text = %s",
        (version_id,),
    ) == [("failed", "dependency_unavailable")]
    assert _version_status(version_id) == "failed"

    # 队列恢复后重试成功
    job_id = _db(
        "SELECT id::text FROM ingestion_jobs WHERE document_version_id::text = %s",
        (version_id,),
    )[0][0]
    r = client.post(f"/jobs/{job_id}/retry", headers=_headers(tokens))
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ready"
    assert _count_chunks(version_id) > 0


def test_deterministic_failure_is_failed_not_raised(client, tokens, ids):
    """原文文件缺失是确定性错误：落 failed + error_code，不抛异常、不重试。"""
    from app.ingestion import ingest_document

    kb = _create_kb(client, tokens, ids)
    uploaded = _upload(client, tokens, kb, "确定性失败验证正文。")
    version_id = uploaded["version_id"]

    # 把盘上的原文删掉，再投一次
    locator = _db(
        "SELECT s.source_locator FROM document_versions v "
        "JOIN sources s ON s.id = v.source_id WHERE v.id::text = %s",
        (version_id,),
    )[0][0]
    original = document_versions.STORAGE_ROOT / locator
    backup = original.with_suffix(".bak")
    shutil.copy2(original, backup)
    original.unlink()
    _db(
        "DELETE FROM indexed_chunks WHERE document_version_id::text = %s", (version_id,)
    )
    _db(
        "UPDATE document_versions SET parse_status='pending' WHERE id::text = %s",
        (version_id,),
    )

    try:
        result = ingest_document.apply(
            kwargs={
                "workspace_id": kb["workspace_id"],
                "document_id": uploaded["document_id"],
                "document_version_id": version_id,
            }
        ).get()
    finally:
        shutil.move(str(backup), str(original))

    assert result == "failed"
    status, _, error_code = _job(uploaded["job_id"])
    assert status == "failed"
    assert error_code == "invalid_document"
    assert _version_status(version_id) == "failed"


def test_g4_document_retry_syncs_job_to_ready(client, tokens, ids):
    """契约 C6：G4 重试成功后，同一版本的 job 不能还显示 failed。"""
    kb = _create_kb(client, tokens, ids)
    uploaded = _upload(client, tokens, kb, "G4 联动验证正文，试用期 3 个月。")
    version_id = uploaded["version_id"]
    _db(
        "DELETE FROM indexed_chunks WHERE document_version_id::text = %s", (version_id,)
    )
    _db(
        "UPDATE document_versions SET parse_status='failed', failure_reason='模拟失败' "
        "WHERE id::text = %s",
        (version_id,),
    )
    _db(
        "UPDATE ingestion_jobs SET status='failed', error_code='indexing_failed' "
        "WHERE id::text = %s",
        (uploaded["job_id"],),
    )

    r = client.post(
        f"/documents/{uploaded['document_id']}/retry", headers=_headers(tokens)
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "ready"
    assert _job(uploaded["job_id"])[0] == "ready"


def test_delete_document_is_not_blocked_by_jobs(client, tokens, ids):
    """Day04 之后每次上传都有 job 行，删文档不能被外键挡住。"""
    kb = _create_kb(client, tokens, ids)
    uploaded = _upload(client, tokens, kb, "删除验证正文，加班需审批。")

    r = client.delete(f"/documents/{uploaded['document_id']}", headers=_headers(tokens))
    assert r.status_code == 204, r.text
    assert (
        _db(
            "SELECT count(*) FROM ingestion_jobs WHERE document_id::text = %s",
            (uploaded["document_id"],),
        )[0][0]
        == 0
    )


# ------------------------------------------------------------------ 真实 worker


@pytest.mark.skipif(
    os.environ.get("TEST_REDIS") != "1",
    reason="需要 TEST_REDIS=1 且本地 Redis 可达（CI 里会设）",
)
def test_real_worker_end_to_end(client, tokens, ids, monkeypatch):
    """关掉 eager，起一个真实 worker（--pool=solo）把任务从 Redis 取走执行。

    只验证异步链路本身：消息真的进了 broker、真的被另一个进程取走执行、
    状态真的写回库里。eager 模式跳过的正是这一段。
    """
    import subprocess
    import sys

    monkeypatch.setenv("CELERY_TASK_ALWAYS_EAGER", "0")
    # 测试进程的原文目录是临时目录（conftest 的 _isolated_storage），
    # worker 是另一个进程，必须让它看到同一个目录
    worker_env = dict(os.environ)
    worker_env["DOCUMENT_STORAGE_ROOT"] = str(document_versions.STORAGE_ROOT)

    worker = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "celery",
            "-A",
            "app.ingestion",
            "worker",
            "--pool=solo",
            "--loglevel=warning",
            "--without-gossip",
            "--without-mingle",
        ],
        cwd=str(Path(__file__).resolve().parents[1]),
        env=worker_env,
    )
    try:
        kb = _create_kb(client, tokens, ids)
        uploaded = _upload(client, tokens, kb, "真实 worker 验证正文，年假 10 天。")

        # 非 eager：响应返回时任务还在排队
        assert uploaded["status"] == "pending"
        assert _job(uploaded["job_id"])[0] == "queued"

        deadline = time.time() + 90
        while time.time() < deadline:
            if _job(uploaded["job_id"])[0] in ("ready", "failed"):
                break
            time.sleep(1)

        assert _job(uploaded["job_id"])[0] == "ready"
        assert _version_status(uploaded["version_id"]) == "ready"
        assert _count_chunks(uploaded["version_id"]) > 0
    finally:
        worker.terminate()
        try:
            worker.wait(timeout=10)
        except subprocess.TimeoutExpired:
            worker.kill()
