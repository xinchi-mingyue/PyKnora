-- 002：为“状态回写”补一个失败原因列
--
-- 为什么要加：
--   契约 B1 第 3 条要求 2B 回传 {version_id, status, chunk_count, error}，
--   由 2A 落库；但 001 的 document_versions 只有 parse_status，
--   error 没有落点，失败后无法回答“为什么失败”。
--
-- 可重复执行：ADD COLUMN IF NOT EXISTS，重复跑不报错。
-- 应用方式：
--   psql "$DATABASE_URL" -f migrations/002_add_failure_reason.sql
--   或 docker compose exec -T db psql -U postgres -d pyknora -f /dev/stdin < migrations/002_add_failure_reason.sql
--
-- 注意：这一列只在 2B 回传 failed 时写值，ready/processing 时由 2A 清空，
--       避免“重试成功但历史错误还在”的假象。

ALTER TABLE document_versions
    ADD COLUMN IF NOT EXISTS failure_reason TEXT;

COMMENT ON COLUMN document_versions.failure_reason IS
    '2B 处理失败时的错误摘要（契约 B1 第 3 条）；成功时置 NULL';
