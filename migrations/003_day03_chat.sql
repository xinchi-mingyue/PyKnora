-- 003：Day03 可信问答所需表
--
-- 新增四张表：
--   conversations      会话（绑定可访问的 kb 集合）
--   messages           用户/助手消息（assistant 带状态）
--   message_citations  回答引用（只存定位与哈希，不存正文）
--   agent_runs         一次问答的运行记录（状态、预算、终态）
--
-- 可重复执行：全部使用 IF NOT EXISTS。
-- 说明：message_citations 不对 chunk/version 建外键——片段被删除后引用要保留审计，
--       读取时按"KB 可读 + 文档未删 + 仍是当前版本"重新校验。

CREATE TABLE IF NOT EXISTS conversations (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    workspace_id UUID NOT NULL REFERENCES workspaces(id),
    user_id      UUID NOT NULL REFERENCES users(id),
    title        TEXT NOT NULL DEFAULT '',
    kb_ids       UUID[] NOT NULL DEFAULT '{}',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    closed_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_conversations_ws_user
    ON conversations (workspace_id, user_id);

CREATE TABLE IF NOT EXISTS messages (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id UUID NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
    content         TEXT NOT NULL,
    status          TEXT NOT NULL CHECK (
        status IN ('running', 'completed', 'abstained', 'cancelled', 'timed_out', 'failed')
    ),
    run_id          UUID,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation
    ON messages (conversation_id, created_at);

CREATE TABLE IF NOT EXISTS message_citations (
    id                   UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    message_id           UUID NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    chunk_id             UUID NOT NULL,
    document_version_id  UUID NOT NULL,
    start_offset         INTEGER NOT NULL,
    end_offset           INTEGER NOT NULL,
    quote_hash           TEXT NOT NULL,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_message_citations_message
    ON message_citations (message_id);

CREATE TABLE IF NOT EXISTS agent_runs (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    conversation_id UUID NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    user_id         UUID NOT NULL REFERENCES users(id),
    status          TEXT NOT NULL CHECK (
        status IN ('running', 'completed', 'abstained', 'cancelled', 'timed_out', 'failed')
    ),
    error_code      TEXT,
    usage           JSONB NOT NULL DEFAULT '{}'::jsonb,
    started_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    finished_at     TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_conversation
    ON agent_runs (conversation_id, started_at);
