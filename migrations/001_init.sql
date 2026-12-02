-- PyKnora Day2 数据库骨架：9 张表
-- 依据：Day02 学生讲义 4.2 最小数据模型示例
-- 说明：本脚本只建表，可重复执行（IF NOT EXISTS 不会删除已有数据）。
--       外键只保证引用完整性；工作区隔离必须在服务层额外校验（见讲义 4.2 工程风险提示）。
--       本版本已按讲义 4.2 工程风险提示补上复合外键：
--       1. documents(kb_id, workspace_id) → knowledge_bases(id, workspace_id)：防止把 A 工作区的文档挂在 B 工作区知识库下
--       2. documents(current_version_id, id) → document_versions(id, document_id)：防止 current_version_id 指向其他文档的版本
--       循环依赖（documents ↔ document_versions）通过 ALTER TABLE 在建表后补加。

CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- 1. 工作区：首层授权边界
CREATE TABLE IF NOT EXISTS workspaces (
    id          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name        TEXT NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 2. 用户
CREATE TABLE IF NOT EXISTS users (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    external_subject TEXT UNIQUE NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- 3. 成员关系：用户在工作区里的角色
CREATE TABLE IF NOT EXISTS memberships (
    user_id      UUID NOT NULL REFERENCES users(id),
    workspace_id UUID NOT NULL REFERENCES workspaces(id),
    role         TEXT NOT NULL CHECK (role IN ('admin', 'contributor', 'reader')),
    PRIMARY KEY (user_id, workspace_id)
);

-- 4. 知识库
--    UNIQUE (id, workspace_id) 供 documents 的复合外键引用
CREATE TABLE IF NOT EXISTS knowledge_bases (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id        UUID NOT NULL REFERENCES workspaces(id),
    name                TEXT NOT NULL,
    description         TEXT DEFAULT '',
    active_generation_id UUID,
    deleted_at          TIMESTAMPTZ,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (id, workspace_id)
);
CREATE INDEX IF NOT EXISTS idx_kb_workspace ON knowledge_bases (workspace_id);

-- 5. 逻辑文档（同一份制度的稳定业务对象）
--    复合外键 (kb_id, workspace_id) 确保文档所属知识库与文档所属工作区一致
--    current_version_id 的复合外键在建表后补加（循环依赖）
CREATE TABLE IF NOT EXISTS documents (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id      UUID NOT NULL REFERENCES workspaces(id),
    kb_id             UUID NOT NULL,
    logical_name      TEXT NOT NULL,
    current_version_id UUID,
    deleted_at        TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    FOREIGN KEY (kb_id, workspace_id)
        REFERENCES knowledge_bases(id, workspace_id)
);
CREATE INDEX IF NOT EXISTS idx_doc_kb ON documents (kb_id);

-- 6. 来源记录
CREATE TABLE IF NOT EXISTS sources (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id      UUID NOT NULL REFERENCES workspaces(id),
    source_type       TEXT NOT NULL CHECK (source_type IN ('upload', 'url')),
    source_locator    TEXT NOT NULL,
    imported_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    source_title      TEXT,
    permission_note   TEXT,
    imported_by       UUID REFERENCES users(id),
    original_filename TEXT,
    mime_type         TEXT
);

-- 7. 文档版本：内容快照，用 SHA-256 去重
--    UNIQUE (id, document_id) 供 documents 的复合外键引用
CREATE TABLE IF NOT EXISTS document_versions (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    document_id   UUID NOT NULL REFERENCES documents(id),
    source_id     UUID NOT NULL REFERENCES sources(id),
    content_sha256 TEXT NOT NULL,
    version_no    INTEGER NOT NULL,
    parse_status  TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (document_id, version_no),
    UNIQUE (document_id, content_sha256),
    UNIQUE (id, document_id)
);
CREATE INDEX IF NOT EXISTS idx_dv_document ON document_versions (document_id);

-- 8. 索引代次：G1/G2 双代次，active_generation_id 存在知识库上
CREATE TABLE IF NOT EXISTS index_generations (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    kb_id             UUID NOT NULL REFERENCES knowledge_bases(id),
    generation_no     INTEGER NOT NULL,
    config_fingerprint TEXT NOT NULL,
    status            TEXT NOT NULL CHECK (status IN ('building', 'ready', 'active', 'retired', 'failed')),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (kb_id, generation_no)
);
CREATE INDEX IF NOT EXISTS idx_ig_kb ON index_generations (kb_id);

-- 9. 索引片段：今天授权检索直接查 content 字段即可
CREATE TABLE IF NOT EXISTS indexed_chunks (
    id                 UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    generation_id      UUID NOT NULL REFERENCES index_generations(id),
    document_version_id UUID NOT NULL REFERENCES document_versions(id),
    chunk_no           INTEGER NOT NULL,
    content            TEXT NOT NULL,
    source_position    TEXT NOT NULL,
    UNIQUE (generation_id, document_version_id, chunk_no)
);
CREATE INDEX IF NOT EXISTS idx_chunks_generation ON indexed_chunks (generation_id);

-- 10. 补加循环依赖的复合外键（建表后执行）
--     documents.current_version_id 必须确实属于同一文档
--     先 DROP IF EXISTS 再 ADD：ADD CONSTRAINT 本身不支持 IF NOT EXISTS，
--     不这样写第二次执行会报 "constraint ... already exists"，与文件头"可重复执行"矛盾
ALTER TABLE documents DROP CONSTRAINT IF EXISTS fk_documents_current_version;
ALTER TABLE documents ADD CONSTRAINT fk_documents_current_version
    FOREIGN KEY (current_version_id, id)
    REFERENCES document_versions(id, document_id);
