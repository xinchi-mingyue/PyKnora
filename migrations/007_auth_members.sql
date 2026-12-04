-- 007：账号登录 + 工作区成员管理（Day02 遗留 N1，FR-001）
--
-- 为什么要加：
--   Day02～Day04 的"登录"是粘贴本机签发的令牌（Mock 身份），没有账号，也没有成员管理接口：
--   一个人要进工作区，只能让别人直接往 memberships 表里插一行。
--   本迁移给 users 加账号字段，成员关系表沿用 001 的 memberships，不改结构。
--
-- 为什么 email 可空、不建新表：
--   夹具、评测种子和已有的演示用户都没有邮箱，NOT NULL 会让它们全部失效。
--   可空 + 部分唯一索引，等于"有邮箱的必须唯一，没邮箱的不受影响"。
--   external_subject 仍是 NOT NULL UNIQUE：注册用户写 local:<email>，旧用户保留原值。
--
-- 口令不存明文：password_hash 是 scrypt 摘要（格式见 app/auth/password.py），可空表示"此用户没有密码"
-- （只能用签发令牌进入）。
--
-- 可重复执行：ADD COLUMN IF NOT EXISTS / CREATE INDEX IF NOT EXISTS。
-- 应用方式：
--   docker exec -i pyknora-db psql -U postgres -d pyknora < migrations/007_auth_members.sql

ALTER TABLE users ADD COLUMN IF NOT EXISTS email TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name TEXT;

-- 部分唯一索引：只约束有邮箱的行；lower() 保证 A@x.com 与 a@x.com 是同一个账号
CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email_lower
    ON users (lower(email))
    WHERE email IS NOT NULL;
