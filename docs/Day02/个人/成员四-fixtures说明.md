# 成员四 Fixtures 说明（检索与引用的测试数据）

> 对应：Day02 讲义 附录 A；契约 C3；`tests/conftest.py` 的 seed 数据。
> 作用：用**固定的、可复现的** A/B 两套数据，证明"检索只给有权的人、引用删除后失效"。

---

## 1. Fixtures 是什么

Fixtures（测试夹具）是**测试运行前自动准备好的样本数据**。这里指两样东西：

1. **数据文件**：`tests/fixtures/` 下的 MD 文件和问题清单；
2. **数据库 seed**：`tests/conftest.py` 里用固定 UUID 写进 9 张表的 A/B 工作区数据。

核心原则：**固定 UUID + `ON CONFLICT DO NOTHING`**，可以重复执行、不清库、跨机器一致。

---

## 2. 数据文件清单（讲义附录 A）

| 文件 | 内容 | 用途 |
|---|---|---|
| `fixtures/workspace-a/travel_policy_v1.md` | 差旅制度，住宿上限 **500 元** | 正常检索、版本对比的 v1 |
| `fixtures/workspace-a/travel_policy_v2.md` | 差旅制度，住宿上限 **600 元** | 改内容后 v2 生效、v1 退出 |
| `fixtures/workspace-b/finance_secret.md` | 含唯一标记 **「B工作区保密制度正文」** | 跨区泄露断言的唯一标记 |
| `fixtures/questions.json` | Q01 授权查询 / Q02 跨区查询 / Q03 旧引用 | 三类问题的预期结果 |

> **「B工作区保密制度正文」是全组唯一的泄露标记**：任何越权测试都断言"响应里不含这几个字"。

---

## 3. 数据库里造了什么（conftest 的 `ids` 夹具）

### 3.1 组织关系

```
工作区 A（研发，wa）                 工作区 B（财务，wb）
├─ kb_a「研发规范库」                ├─ kb_b「财务制度库」
│   └─ doc_a「差旅报销制度」          │   ├─ doc_b「财务管理制度」→ ver_b
│       └─ ver_a → chunk_a            │   │    └─ chunk_b（含保密标记）
│                                     │   └─ doc_deleted（已删除）→ ver_deleted
└─ user_a(contributor)               │        └─ chunk_deleted
   admin_a(admin)                    └─ user_b(reader)
```

### 3.2 固定 ID 与角色

| 名称 | 角色/含义 |
|---|---|
| `user_a` / `admin_a` | 工作区 A 的 contributor / admin |
| `user_b` | 工作区 B 的 reader |
| `kb_a` / `kb_b` | 两个工作区的知识库 |
| `chunk_a` / `chunk_b` | 两个工作区的片段（`chunk_b` 含保密标记） |
| `citation_b` | = `chunk_b`（cid 即片段 ID） |
| `deleted_citation` | = `chunk_deleted`（已删文档的旧片段） |

### 3.3 关键设计点

- `doc_deleted` 在 seed 时把 `deleted_at` 设为非空 → **模拟"文档已删除"**；
- `chunk_deleted` 仍留在 `indexed_chunks` 里 → **模拟"删了文档但旧片段还在"的残留**，专门测 AUTH-10；
- 片段的 `source_position` 存 JSON 字符串：`{"char_start":0,"char_end":41,"section":"1. 住宿标准"}`。

---

## 4. 三个夹具（`tests/conftest.py`）

| 夹具 | 提供什么 |
|---|---|
| `client` | FastAPI `TestClient` |
| `tokens` | 三个身份的 **签名令牌**（`issue_token(ID[...])`），不是明文 user_id |
| `ids` | A/B 两套资源 ID + `secret_marker`，并**负责 seed 写库** |

> `tokens` 是服务端签发的真令牌：用 `AUTH_SECRET` 做 HMAC 签名。**不要再把 `Bearer <user_id>` 当令牌**——那是旧版假桩，现已失效。

---

## 5. 为什么这样设计

| 设计 | 原因 |
|---|---|
| 固定 UUID + `ON CONFLICT DO NOTHING` | 幂等、可重复跑、多人共享库不互相污染 |
| A/B 两个工作区 | 能造出"跨工作区"这条最关键的安全边界 |
| 保密标记 | 断言"没泄露"时有个**唯一可搜的字串**，比看状态码可靠 |
| `deleted_citation` 保留 | 专门测"删除后旧引用/旧片段不能绕过"（AUTH-10） |
| 版本 v1/v2 | 测"改内容后旧版本退出当前检索" |
| 签名令牌 | 身份不能被客户端伪造（AUTH-12 的基础） |

---

## 6. 与本模块测试的对应

| 用例 | 用哪些 fixture |
|---|---|
| 正常检索 | `client` + `tokens.user_a` + `ids.kb_a` |
| AUTH-07 跨区检索 | `tokens.user_a` 搜 `ids.kb_b`，断言无 `secret_marker` |
| AUTH-08 跨区打开引用 | `tokens.user_a` 打开 `ids.citation_b` |
| AUTH-10 已删文档旧引用 | `tokens.user_b` 打开 `ids.deleted_citation` |

---

## 7. 使用注意

1. **前置条件**：`docker compose up -d` 且已建 9 张表，否则 `ids` 夹具写库会失败；
2. **共享库**：seed 是幂等的，但跑测试前最好确认没人在演示，别跑 `reset_db.sql`；
3. **令牌**：`tokens` 由 `conftest` 现场签发；手动 curl 测试要用 `issue_token()`，不能手写 `Bearer user_id`；
4. **别改固定 UUID**：AUTH 用例和 `questions.json` 都依赖它们，改了要全组同步。
