-- 008：片段向量列（Day02 遗留 N4，FR-006「关键词 + 语义一起找」）
--
-- 为什么要加：
--   四种检索模式（keyword / keyword_terms / trgm / fusion）全是字面匹配：
--   问句换了说法、语料用了同义词，就一个字都对不上。语义检索需要每个片段有一个向量。
--
-- 为什么是 768 维：
--   本机 ollama 的 nomic-embed-text 输出 768 维（已实测）。vector(n) 的 n 必须与模型输出
--   严格一致，换模型就要重建本列并重新回填——不是改个数字的事。
--
-- 为什么可空：
--   迁移 008 之前入库的片段没有向量；EMBEDDING_ENABLED=0 时新片段也不算向量。
--   hybrid 检索对空值行自动只走字面分支，所以"没向量"不是错误，是降级。
--   存量用 scripts/backfill_embeddings.py 回填。
--
-- 索引：
--   HNSW + vector_cosine_ops 对应 `<=>`（余弦距离）。nomic-embed-text 的输出已归一化，
--   余弦与内积等价，选余弦是因为它对未归一化的输入也成立。
--   注意：hybrid 的 SQL 把范围先收进 CTE，优化器在当前 240 行规模下不会走这个索引；
--   建它是为了数据量上来后不用补，不是为了现在的延迟。
--
-- 可重复执行：ADD COLUMN IF NOT EXISTS / CREATE INDEX IF NOT EXISTS。
-- 前置：镜像自带 pgvector 0.8.7（pg_available_extensions 里有 vector），不需要换镜像。
-- 应用方式：
--   docker exec -i pyknora-db psql -U postgres -d pyknora < migrations/008_chunk_embeddings.sql

CREATE EXTENSION IF NOT EXISTS vector;

ALTER TABLE indexed_chunks ADD COLUMN IF NOT EXISTS embedding vector(768);

CREATE INDEX IF NOT EXISTS idx_chunks_embedding_hnsw
    ON indexed_chunks USING hnsw (embedding vector_cosine_ops);
