# Day03 评测数据 seed 设计（M2-3）

> 负责人：成员二
> 版本：v1.0（2026-12-03）
> 对应实现：`scripts/seed_eval.py`、`eval/seed_state.json`
> 判定口径：`docs/Day03/02-固定评测集与口径.md`（本文件只管“数据怎么造”，不管“怎么判”）

---

## 1. 目标与边界

**目标**：一套可重复执行的 seed，造出两个互相隔离的工作区，使 45 题里的 35 answer / 5 deny / 5 abstain 能在同一份数据上跑完。

**边界**：

- 不新增注册、建工作区接口（Day02 没有），工作区/用户/成员/KB 用固定 UUID + SQL 直插；
- 文档导入**仍走真实 HTTP 路由**（鉴权 → 校验 → 切片 → 状态回写），不直接往 `indexed_chunks` 写行；
- 不扩展上传格式，语料只提交 `.md`（`.doc` / `.pdf` 的转换见 `eval/corpus/README.md`）。

---

## 2. 对象与固定 ID

| 对象 | ID | 名称 / 角色 | 说明 |
|---|---|---|---|
| 工作区 A | `aaaaaaaa-0000-4000-8000-0000000000a1` | 评测工作区A | 员工手册所在，answer 题的目标 |
| 工作区 B | `aaaaaaaa-0000-4000-8000-0000000000a2` | 评测工作区B | 财务制度所在，deny 的越权目标 |
| 用户 A | `bbbbbbbb-0000-4000-8000-0000000000a1` | `external_subject = eval-a` | ws-a 的 `admin` |
| 用户 B | `bbbbbbbb-0000-4000-8000-0000000000a2` | `external_subject = eval-b` | ws-b 的 `admin` |
| KB A | `cccccccc-0000-4000-8000-0000000000a1` | 「员工手册」 | 归属 ws-a |
| KB B | `cccccccc-0000-4000-8000-0000000000a2` | 「财务制度」 | 归属 ws-b |

三张表都用 `ON CONFLICT DO NOTHING`，重复执行不报错、不重置数据：

```sql
INSERT INTO workspaces (id, name) VALUES (...) ON CONFLICT (id) DO NOTHING;
INSERT INTO users (id, external_subject) VALUES (...) ON CONFLICT (id) DO NOTHING;
INSERT INTO memberships (user_id, workspace_id, role) VALUES (...) ON CONFLICT DO NOTHING;
INSERT INTO knowledge_bases (id, workspace_id, name) VALUES (...) ON CONFLICT (id) DO NOTHING;
```

---

## 3. 隔离与授权关系

```
用户 A --admin--> ws-a --1:1--> KB A（员工手册 v1→v2）
用户 B --admin--> ws-b --1:1--> KB B（基本财务管理制度）
无跨区成员关系：A 不在 ws-b，B 不在 ws-a
```

- “A 只能进 A、B 只能进 B”**由鉴权层保证**，不靠评测脚本自觉：
  检索入口先用 `kid` 查库拿真实 `workspace_id`（不信 URL 里的 `wid`），再 `require(principal, workspace_id, "kb:read")`，最后按 `active_generation_id` + 各文档 `current_version_id` 限定候选集——**先限定范围再检索，不存在“先全库搜再过滤”**。
- deny 题期望 **404 而不是 403**：`require()` 在跨工作区、且无成员关系时按“资源不存在”处理，不泄露 KB 是否存在。
- 两个 KB 不共享文档、不共享代次，避免“隔离靠约定”。

---

## 4. 语料与版本链

| 文件 | 实测 SHA-256 | 用途 |
|---|---|---|
| `员工手册v1.md` | `e0ff204b5354d0256d8ea0063ae8d82783503500304706a443761b9b8e9ba348` | 旧版本，只作为 v2 的历史版本存在 |
| `员工手册v2.md` | `723cacb158beec364902609b9caeb4743b373caa0b402ce0e0523ec58a95aabc` | 当前版本，35 道 answer 题的证据来源 |
| `基本财务管理制度.md` | `19175740d6954792c419bef3aefcdadf6d51cff5da2a167ca82abb955a750362` | ws-b，deny 目标 |

版本关系：

```
POST .../documents           → documents(v1) + document_versions(no=1)
POST /documents/{did}/versions → document_versions(no=2)，current_version_id 指向 v2
UPDATE documents SET logical_name = '员工手册v2.md'
```

- v1 退出检索**不靠状态字段**，靠“不在 `current_version_id` 指向的版本集合里”，本轮不新增 `superseded`；
- `logical_name` 必须统一成 `员工手册v2.md`，因为检索返回的 `document_name` 取它，评测的 `gold_document` 也写它，两边不一致会直接判 FAIL；
- v1/v2 的五处实质差异（Q41–Q45 依赖）见 `eval/corpus/README.md` §4，本文件不重复。

---

## 5. 导入时序（`scripts/seed_eval.py` 实际顺序）

1. SQL 建 workspaces / users / memberships / knowledge_bases（幂等）；
2. `TestClient(app)` + `issue_token(USER_A/USER_B)` 拿令牌，**不依赖 8000 端口是否在跑**；
3. 用户 A 上传 `员工手册v1.md` → `202`，得到 `document_id` / `version_id`；
4. 用户 A 对同一 `document_id` 提交 v2 → 版本号 +1，`current_version_id` 指向 v2；
5. SQL 把该文档 `logical_name` 改为 `员工手册v2.md`；
6. 用户 B 上传 `基本财务管理制度.md` 到 ws-b；
7. 写 `eval/seed_state.json`。

### 5.1 关键副作用：第一次上传会自动建代次

`app/services/document_versions.py::_index_new_version`：

```python
generation_id = kb.active_generation_id
created = generation_id is None
if created:
    generation_id = start_generation(...)   # 建 G1
index_version(...)                          # 切片写入该代次
if created:
    validate_generation(...); activate_generation(...)   # 校验后激活
```

推论，必须校验：

- **seed 完成后 `knowledge_bases.active_generation_id` 必须非空**，否则 `POST /search` 直接返回 `{"items": []}`（`app/api/search.py` 第 50–52 行），评测会得到“全 0 命中”的假象；
- 第二份文档（v2 与 ws-b 的财务制度）写入**已有代次**，不新开代次——这是“换内容 = 新版本，不是新代次”的约定；
- 建代次失败会让版本停在 `failed`，但上传接口可能已返回 `202`，所以 seed 后要查状态，不要只看 HTTP 码。

---

## 6. `seed_state.json` 的字段与缺口

现有（供 run 与报告引用）：

```json
{
  "ws_a": {"workspace_id": "...", "kb_id": "...", "user_id": "..."},
  "ws_b": {"workspace_id": "...", "kb_id": "...", "user_id": "..."},
  "documents": [
    {"name": "员工手册v2.md", "document_id": "...", "version_id": "...", "sha256": "..."},
    {"name": "基本财务管理制度.md", "document_id": "...", "version_id": "...", "sha256": "..."}
  ]
}
```

建议补三个字段（成员三锁 `index_version`、复现基线时要用）：

| 字段 | 位置 | 为什么 |
|---|---|---|
| `generation_id` | 每个 workspace 下 | 报告要写清“这一轮跑在哪个代次上”，回滚才有对照 |
| `chunk_count` | 每个 document 下 | 判断“0 命中”是查询问题还是切片没写进去 |
| `dataset_sha256` | 顶层 | 与结果 JSON 的 `meta` 对账，防止再出现“结果与数据集不是同一份” |

注意：`documents` 只有 2 条，v1 不单列——它是 v2 的历史版本，不是独立文档。

---

## 7. 幂等与重建

- 默认：`seed_state.json` 存在就直接退出，不重复导入（文档 ID 每次都会变，重复导入会污染 `seed_state`）。
- 重建：`uv run python scripts/seed_eval.py --force`。
- `--force` 的清库顺序（契约 B4，缺一步就会因外键或残留代次失败）：

```
documents.current_version_id = NULL
  → indexed_chunks（按 document_version 归属删）
  → index_generations
  → document_versions
  → documents
  → knowledge_bases.active_generation_id = NULL
```

- 已知坑：`eval/run_eval.py seed` 内部写死 `force=False`，只在首次 seed 时有用；要重建必须直接调 `scripts/seed_eval.py --force`。

---

## 8. 验收清单（seed 后逐条跑）

```sql
-- 1) 两个 KB 都已有活动代次（必须非空）
SELECT id, name, active_generation_id IS NOT NULL AS has_active
  FROM knowledge_bases
 WHERE id IN ('cccccccc-0000-4000-8000-0000000000a1',
              'cccccccc-0000-4000-8000-0000000000a2');

-- 2) 员工手册只有 v2 是当前版本，且只有一个文档
SELECT logical_name, current_version_id IS NOT NULL AS has_current
  FROM documents WHERE kb_id = 'cccccccc-0000-4000-8000-0000000000a1';

-- 3) 片段确实写进了活动代次
SELECT generation_id, count(*) FROM indexed_chunks
 WHERE document_version_id IN (
   SELECT id FROM document_versions WHERE document_id IN (
     SELECT id FROM documents WHERE kb_id = 'cccccccc-0000-4000-8000-0000000000a1'))
 GROUP BY generation_id;
```

```text
4) A 的令牌检索 KB A → 200 且有 items
5) A 的令牌检索 KB B → 404，响应不含「基本财务管理制度」「差旅」「报销」等词
6) 用原文词「入职指引」检索 → 能命中（证明数据侧健康，不是查询问题）
```

> 第 6 条是分界线：原文词能命中而自然语言问句不能，说明问题在查询表达，不在解析或索引——这正是 FS-01/FS-02 的判据（见 `05-失败样本记录.md`）。

---

## 9. 与其他文件的关系

| 文件 | 关系 |
|---|---|
| `scripts/seed_eval.py` | 本设计的实现，改动实现要同步本文件 |
| `eval/seed_state.json` | seed 产物，run 与报告引用 |
| `eval/rag_eval_set.json` | 消费方：45 题的 `workspace` 字段决定查哪套 KB |
| `docs/Day03/02-固定评测集与口径.md` | 判定口径；本文件不重复判定规则 |
| `docs/Day03/05-失败样本记录.md` | 失败样本引用 seed 后的真实运行结果 |
