-- 004：检索相似度依赖（pg_trgm）
--
-- 为什么要加：
--   M3-1 要把检索从「整句子串 ILIKE + ORDER BY chunk_no」换成「相似度打分排序」，
--   需要 similarity(text, text) 与 % 操作符，这两者都由 pg_trgm 提供。
--   不装扩展时 SQL 会直接报：
--       function similarity(text, text) does not exist
--
-- 为什么是 pg_trgm 而不是全文检索：
--   to_tsvector 依赖中文分词器（zhparser / pg_jieba），当前镜像里没有，也装不上；
--   pg_trgm 按「连续 3 个字符」切分，不依赖分词，contrib 自带，零外部服务。
--   代价是它只认字面重叠、不理解语义，同义改写覆盖不到。
--
-- 索引说明（容易误解，写清楚）：
--   GIN(gin_trgm_ops) 能加速 `content % 'query'` 这类过滤，
--   但对 `ORDER BY similarity(content, ...) DESC` 无效——排序仍需逐行计算。
--   当前 indexed_chunks 只有 240 行，索引收益接近 0；先建上，避免数据量
--   增长后再补（建索引本身是幂等的，重复执行不报错）。
--
-- 可重复执行：CREATE EXTENSION / CREATE INDEX 均带 IF NOT EXISTS。
-- 应用方式：
--   docker exec -i pyknora-db psql -U postgres -d pyknora < migrations/004_day03_trgm.sql
--
-- 注意：本文件必须排在 001 之后——索引建在 indexed_chunks 上，依赖 001 建表。

CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE INDEX IF NOT EXISTS idx_chunks_content_trgm
    ON indexed_chunks USING gin (content gin_trgm_ops);
