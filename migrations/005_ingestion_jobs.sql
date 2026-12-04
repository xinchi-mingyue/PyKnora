-- 005：异步入库任务（Day04，Celery）
--
-- 为什么要加：
--   Day04 把「解析 → 切片 → 建代次 → 切 active」从 HTTP 请求里搬到 Celery worker。
--   上传接口只做快事：事务内登记文档 + 本表一行（queued），事务提交后投递任务，
--   立即返回。慢活由 worker 完成，前端轮询 GET /jobs/{job_id} 看进度。
--
-- 为什么状态不放在 Celery 的 result backend 里：
--   result backend 没有租户与权限的概念，也没法和工作区授权、审计放进同一套模型。
--   所以任务状态全部写在本表，Celery 侧设 task_ignore_result=True。
--
-- 为什么唯一键是 (document_id, document_version_id)：
--   broker 只保证 at-least-once，重复投递是常态（worker 崩溃重投、卡死任务人工重投）。
--   同一个版本只允许有一行，重复投递只把 attempt_count 加一；
--   真正防止重复建版本/重复写片段的是任务体里的幂等检查，本表唯一约束是它的兜底。
--   注意列名用 document_version_id——本仓库没有 sources / source_versions 表，
--   版本就是 document_versions（004 之后的契约 C2）。
--
-- 为什么 updated_at 由应用层显式更新、不用触发器：
--   「卡死任务」判定靠 updated_at 距今是否超过 10 分钟（契约 C4）。
--   状态流转点必须由应用层显式写 updated_at = now()，逻辑保持在 Python 侧可见、可测；
--   触发器会把这条规则藏进数据库，改的时候容易漏。
--
-- 可重复执行：CREATE TABLE / CREATE INDEX 均带 IF NOT EXISTS。
-- 应用方式：
--   docker exec -i pyknora-db psql -U postgres -d <你的库> < migrations/005_ingestion_jobs.sql
--
-- 注意：本文件必须排在 001 之后——外键引用 workspaces / documents / document_versions。
--       编号是 005 而不是 004：004 已被 Day03 的 004_day03_trgm.sql 占用。

CREATE TABLE IF NOT EXISTS ingestion_jobs (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id        UUID NOT NULL REFERENCES workspaces(id),
    document_id         UUID NOT NULL REFERENCES documents(id),
    document_version_id UUID NOT NULL REFERENCES document_versions(id),
    status              TEXT NOT NULL DEFAULT 'queued' CHECK (
                            status IN ('queued', 'running', 'ready', 'failed')
                        ),
    attempt_count       INTEGER NOT NULL DEFAULT 0,
    error_code          TEXT,
    error_message       TEXT,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (document_id, document_version_id)
);

-- 状态流转与卡死判定都按 status 过滤、按 updated_at 比较
CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_status_updated
    ON ingestion_jobs (status, updated_at);

-- 按文档查它的任务（文档详情页 / 成员一越权用例会用到）
CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_document
    ON ingestion_jobs (document_id);
