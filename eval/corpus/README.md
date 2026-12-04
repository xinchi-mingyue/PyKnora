# eval/corpus 语料说明

> 生成日期：2026-12-03
> 用途：Day03 固定评测集的语料（ws-a 员工手册 v1/v2；ws-b 财务制度）
> 原则：只提交转换后的 `.md`；原始 `.doc` / `.pdf` 留在 `D:\class_Model3\工作汇总\eval_source\`，不进仓库。

## 1. 来源与哈希

| 原始文件 | SHA-256 | 转换后 | SHA-256 |
|---|---|---|---|
| `员工手册v1.doc` | `5137a059aca2fc17a4b84d219f9bdafbc5c2bf5043cd976d088b244e073b09cb` | `员工手册v1.md` | `e0ff204b5354d0256d8ea0063ae8d82783503500304706a443761b9b8e9ba348` |
| `员工手册v2.doc` | `fd0e19607d6e36bb3f15f0532bf95583ba6481324ac2d86708151a3e7aa471b4` | `员工手册v2.md` | `723cacb158beec364902609b9caeb4743b373caa0b402ce0e0523ec58a95aabc` |
| `基本财务管理制度.pdf` | `ae11fe143c98a36fa74aab40429e55fa3d6adf8e38e4444b7e20c22aa45e1d01` | `基本财务管理制度.md` | `19175740d6954792c419bef3aefcdadf6d51cff5da2a167ca82abb955a750362` |

> 2026-12-03 16:20 更正：右侧三个哈希原记录的是“人工修正前”的中间文件，与仓库中实际提交的 `.md` 不符。上表已按 `sha256sum eval/corpus/*.md` 实测值重写；`员工手册v2.md`、`基本财务管理制度.md` 与 `eval/seed_state.json` 中的 `sha256` 一致。

## 2. 转换方法

### `.doc` → `.md`

1. 用 Word COM 把 `.doc` 另存为 `.docx`（保留标题、编号、表格结构）；
2. `pandoc 员工手册vX.docx -t gfm --wrap=none -o 员工手册vX.md`；
3. 人工检查：章节标题、编号格式、全角字符未被破坏。

### `.pdf` → `.md`

```bash
pdftotext -layout -enc UTF-8 基本财务管理制度.pdf 基本财务管理制度.md
```

PDF 是版式文件，转换后保留文字与条款；页眉页脚/表格线可能残留，不影响关键词与事实匹配。

## 3. 人工修正

| 位置 | 修正 | 原因 |
|---|---|---|
| `员工手册v2.md` §9 女员工产假 | 原表格改为正文句：`非晚育 90 天；晚育 120 天。` | Markdown 表格的 `|` 会切断 `expected_facts` 子串匹配，Q09 无法命中 |
| `员工手册v2.md` 文档标题 | 导入时 `logical_name` 统一为 `员工手册v2.md` | 检索返回的 `document_name` 取 `documents.logical_name`，必须与评测集 `gold_document` 一致 |

## 4. 版本关系（v1 → v2）

- 先导入 `员工手册v1.md` 建文档；
- 再通过 `POST /documents/{did}/versions` 提交 `员工手册v2.md`；
- `documents.current_version_id` 指向 v2，v1 退出当前检索。

**已核对的五处差异**（Q41–Q45 依赖这些差异）：

| 题 | 条款 | v1 | v2 |
|---|---|---|---|
| Q41 | 春节假期 | 正月初一至初三，共 3 天 | 每年休假 10 天（腊月二十八至正月初七） |
| Q42 | 晚婚假 | 共 17 天 | 婚假 3 天，晚婚增加为 10 天 |
| Q43 | 丧假 | 直系亲属 3 天 | 直系亲属 5 天（最多不超过 8 天） |
| Q44 | 上班时间 | 未出现 `8：30～12：00` | 上午 8：30～12：00，下午 13：00～17：30 |
| Q45 | 代打卡 | 无此条 | 代他人填写考勤，双方各扣 50 元 |

## 5. 评测集

`eval/rag_eval_set.json` 共 45 题（35 answer / 5 abstain / 5 deny），`gold_document` 已统一为 `.md`。

校验结果：**35 条 answer 题的 `expected_facts` 全部能在 `员工手册v2.md` 中找到**（NFKC + 去空白归一化）。

## 6. 已知限制

- 当前检索是关键词 `ILIKE`，自然语言问句（如“员工每月几号发薪”）不会直接命中，需要 Day03 的查询优化/`score` 排序。
- `班车` 在 v2 的入职引导段落中出现，Q31（公司是否提供免费班车）会命中该片段但答非所问——这正是证据门控要拦截的 `INSUFFICIENT` 场景。
- PDF 转换后的页眉/页码会进入片段，属正常噪声；评测按 `title + expected_facts` 判定，不依赖页码。
