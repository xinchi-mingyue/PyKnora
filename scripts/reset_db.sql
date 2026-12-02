-- PyKnora：清空全部业务数据，保留表结构
--
-- 用途：联调 / 演示 / 测试前，把数据库恢复到"只有表、没有数据"的干净状态。
-- 危险：这是破坏性操作，会删除所有业务数据（含其他人正在用的测试数据）。
--
-- 用法：
--   docker exec -i pyknora-db psql -U postgres -d pyknora < scripts/reset_db.sql
--
-- 共享库使用前必须先在组内确认：此刻没有人在跑测试或演示。

TRUNCATE TABLE
    indexed_chunks,
    index_generations,
    document_versions,
    documents,
    sources,
    knowledge_bases,
    memberships,
    users,
    workspaces
RESTART IDENTITY CASCADE;
