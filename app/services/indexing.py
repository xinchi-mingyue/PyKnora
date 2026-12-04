"""2B 文档处理与索引：解析、切分、增量判定、片段写入。

================================================================================
这个文件是谁的
================================================================================
负责人：成员三（2B 文档处理与索引）
契约依据：docs/Day02/00-波次0契约对齐.md §2（契约 B：数据）、§5 议题二/议题三
任务卡：T10 文档解析、T11 切分与位置记录、T12 向量化与索引写入（Day2 落为"增量索引"）
详细设计：07-成员三-2B文档处理与索引实现方案.md、08-成员三-2B处理流程图与实现方法.md
开发计划：09-成员三-开发计划.md 阶段 1～2、阶段 4（T3-04～T3-11、T3-17～T3-18）

================================================================================
这个文件负责什么（三段话）
================================================================================
1. 变更判定（P2 内容变更检测）
   拿到一个文档的规范化内容 SHA-256，判断它是 new / unchanged / updated，
   这就是验收场景 AC-03"重复导入同一内容不产生第二个版本"的判定权所在。

2. 解析与切分（P4 切分与建索引的前半段）
   TXT/MD 文本 → Block 列表（每块带 char_start / char_end / section）
   → Chunk 列表（每片带 content 与 source_position）。
   核心不变式：text[char_start:char_end] == content，任何时刻都成立。

3. 片段写入（P4 的后半段）
   把 Chunk 写进 indexed_chunks，靠 UNIQUE (generation_id, document_version_id, chunk_no)
   做幂等，靠应用层不判重。

================================================================================
三条硬约定（写进每个函数，不要图省事破坏）
================================================================================
A. 全部接收外部传进来的 conn，本模块不调用 get_db()。
   原因：2A 要在它自己的事务里调我；我另开连接，它回滚不掉我的写入。

B. 全部不 commit。事务归调用方（2A 的路由 / scripts 里的脚本）。
   原因：app/db.py 的 get_db() 是 autocommit=False；实测在已 INTRANS 的连接上
   `with conn.transaction()` 只建 SAVEPOINT，离开后仍是 INTRANS，不会提交。
   所以"包一层"不等于落库，提交必须显式做、且只能由最外层做一次。

C. 不判权限。require() 在路由层调。
   原因：契约 A3 要求角色只存在 memberships 一处，多写一份就是第二套角色表。

================================================================================
绝不做的三件事（做了就是违约，不是风格问题）
================================================================================
1. 不插入 documents、不插入 sources —— 这两个 ID 由 2A 生成，我只消费。
   违反后果：交接① 出现两套文档 ID，联调当天全断。
2. 不写 document_versions.parse_status —— 2B 只回传判定结果，2A 落库。
   违反后果：状态两个写入方互相覆盖，文档永远停在 pending。
3. 不给 indexed_chunks 加 workspace_id / kb_id，不建 vector 列。
   违反后果：造出第二套归属口径；把 ADR-004 的【待验证】偷偷变成既成事实。

================================================================================
接口实现进度
================================================================================
已实现（见文件末尾"实现"分隔线以下）：
    decide(conn, document_id, content_sha256) -> Decision
        三态判定 new / unchanged / updated。
        比骨架里的 tuple 多带 version_no 与 parse_status 两个字段：
        2A 要靠 version_no 算下一个版本号，靠 parse_status 区分"已完成"与
        "上次失败 / 还在跑"——否则他会把一份失败的文档当成"未变更"直接返回。

    index_version(conn, *, generation_id, document_version_id,
                  parsed_text, filename, cfg) -> int
        切分 + executemany + ON CONFLICT DO NOTHING，返回**实际写入行数**。
        第二次调用返回 0 是幂等命中，不是失败——口径见函数 docstring 第 6 段。

    delete_document_chunks(conn, document_id) -> int
        删一份文档在**所有代次、所有版本**里的片段，返回删除行数。
        不带 generation_id 过滤：带上了就只删当前代次，回滚一次内容全回来。
        2A 在删除四步的第 ② 步调它，交接件见 docs/Day02/08-2B交接单.md。

已删除（2026-12-04，Day04 交接 P1 清理）：
    def process_version(conn, *, version_id, parsed_text, filename,
                        generation_id=None) -> dict
    曾是给 2A 的入口空壳，调用即抛 NotImplementedError。删它的依据：
    ① 全仓库零调用点（app/ tests/ scripts/ 三次 grep，只有定义本身）；
    ② 它承诺的职责已由真实链路承担——上传走
       app/services/ingestion_service.py::run_ingestion → document_versions._index_new_version，
       后者会自己建/激活代次并 mark_version_status("ready")，与 process_version
       "代次由调用方给、不写 parse_status" 的契约**方向相反**，硬接会造出第三套入口；
    ③ 契约 v1.7 与 09-遗留问题与Day5交接.md 均登记"空壳不动"，交接清单把清理
       列为 P1，本次按"删掉"选项执行。
    它的失败文案字典 FAILURE_REASONS 保留（见下文），落库归 2A 时仍可用。

================================================================================
配套的纯函数（归属本文件还是拆成独立模块，等阶段 1 开工时定）
================================================================================
    normalize(text) -> str                    # 去 BOM、统一换行、行尾 rstrip、全角转半角
    content_sha256(text) -> str               # sha256(normalize(text))，跨平台一致
    parse_text(text, filename) -> list[Block] # TXT/MD 优先；PDF/DOCX/HTML 等 B1 解卡
    split(blocks, max_chars=400, overlap=50) -> list[Chunk]

注意：normalize() 不用 NFKC。NFKC 会把 ①→1、㈠→(一)，而制度文档的条款编号
正是用户检索时会输入的锚点（STORY-12）。

================================================================================
完成判据（能跑出结果才算完成，不写"实现完成"这种无法验证的话）
================================================================================
□ 同一段带 BOM + CRLF + 全角括号的文本，两次 content_sha256 相同
□ 任取 20 个片段：text[char_start:char_end] == content 全部成立
□ 覆盖检查：所有非空白字符的区间并集覆盖全文，没有字符漏掉
□ 同一 (generation_id, version_id, parsed_text) 连续 ingest 两次，第二次返回 0、行数不变
□ 空文本 → 抛异常，且表内无新增行（不能出现"成功但零片段"）

================================================================================
TODO（按 09-成员三-开发计划.md 的顺序，不许跳步）
================================================================================
[x] T3-04 normalize + content_sha256，含跨平台一致性单测 → app/services/normalize.py
[x] T3-05 TXT/MD 解析出 Block，偏移用游标累加（禁止事后 str.find）→ app/services/parsing.py
[x] T3-06 结构优先切分，content 取自原文切片而非拼接结果 → app/services/chunking.py
[x] T3-08 decide() 三态判定 → 本文件 decide()，测试 tests/test_decide.py
[x] T3-09 index_version() 幂等写入 + 切分为空则抛 → 本文件 index_version()
[x] T3-10 幂等测试（自建数据 + 事务回滚，不复用 conftest 的 doc_a/ver_a）→ tests/test_indexing_db.py
[x] T3-17 process_version() —— 改为**删除**而非实现（2026-12-04）：零调用点，
        职责由 ingestion_service.run_ingestion + document_versions._index_new_version 承担
[x] T3-18 delete_document_chunks() 供 2A 在删除四步的第 ② 步调用
[ ] T3-19 PDF / DOCX / HTML（前置：B1 接口能收文件、B2 文件有落点）

本文件 2026-12-01 20:20 建立骨架；2026-12-01 21:45 补上 decide() 与 Decision；
2026-12-01 22:10 补上 index_version() 与 IndexWriteError；
2026-12-02 10:10 补上 delete_document_chunks()；
2026-12-02 17:50 补上 process_version() 签名空壳与 FAILURE_REASONS 文案字典。
process_version 调用抛 NotImplementedError——这是刻意的，不允许"函数在但返回假值"，
更不允许"函数在但悄悄写 parse_status"。
2026-12-04 17:05 删除 process_version()（Day04 交接 P1）。它从未被调用，
真实链路已由 ingestion_service.run_ingestion 承担；保留"函数在但永远失败"
只会让后来者以为这条口子还等着接。FAILURE_REASONS 保留。"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Literal

from psycopg.rows import tuple_row

from app.services.chunking import (
    DEFAULT_MAX_CHARS,
    DEFAULT_MIN_CHARS,
    DEFAULT_OVERLAP,
    Chunk,
    split,
)
from app.services.parsing import parse_text

# ==============================================================================
# 变更判定
# ==============================================================================

# 视为"这份内容已处理好、可以对外服务"的 parse_status 取值。
#
# 为什么这里是两个词而不是一个：document_versions.parse_status 是 TEXT NOT NULL、
# **没有任何 CHECK 约束**，取值靠小组口头约定，而今天实际存在两套写法——
#   · 成员五 conftest 的种子数据写 'ready'
#   · 08/09 文档约定的回传值是 'succeeded'，由 2A 映射成 'ready' 落库
# 只认一个的后果不对称：漏认会把一份已经索引好的内容判成"没成功过"，
# 于是重复建版本、重复写片段，直接违反 AC-03。多认一个词的代价只是宽容。
# 等 04 Q2 把状态名定死，这个集合收成一个常量。
SUCCESS_PARSE_STATUSES: frozenset[str] = frozenset({"ready", "succeeded"})

Status = Literal["new", "unchanged", "updated"]

__all__ = [
    "DEFAULT_CHUNK_CFG",
    "SUCCESS_PARSE_STATUSES",
    "Decision",
    "IndexWriteError",
    "Status",
    "decide",
    "delete_document_chunks",
    "index_version",
]

_HEX_DIGITS = frozenset("0123456789abcdef")


@dataclass(frozen=True)
class Decision:
    """一次变更判定的结果。

    字段语义按 status 而变，这样 2A 拿到手不需要再查一次库：

        status="new"        version_id=None  version_no=None   parse_status=None
                            这个 document 还一条版本都没有。
        status="unchanged"  version_id=命中的那个版本
                            version_no=命中版本的版本号（不一定是最大的）
                            parse_status=该版本的状态
                            内容与历史某版本逐字节相同，不需要建新版本。
        status="updated"    version_id=None  version_no=当前最大的版本号
                            parse_status=None
                            有版本但内容都不同，需要建 version_no+1。

    为什么 updated 时 version_id 是 None：新版本还不存在，它的 id 要 2A 插完
    才有。硬塞一个旧版本 id 给他，只会让人以为"接着这个版本改"。
    """

    status: Status
    version_id: str | None = None
    version_no: int | None = None
    parse_status: str | None = None

    @property
    def next_version_no(self) -> int:
        """2A 插入新版本时应使用的 version_no。new → 1，updated → 最大号 +1。"""
        return (self.version_no or 0) + 1

    @property
    def is_settled(self) -> bool:
        """内容已存在**且**那个版本确实处理好了，可以直接回"未变更"。

        注意 `status == "unchanged"` 不等于 `is_settled`：
        unchanged 只说明"这份内容以前见过"，那个版本可能上次解析失败了。
        2A 必须看 is_settled 再决定是"直接返回"还是"复用这个版本重试"。
        """
        return (
            self.status == "unchanged" and self.parse_status in SUCCESS_PARSE_STATUSES
        )


_DECIDE_SQL = """
SELECT id::text, version_no, parse_status, content_sha256
  FROM document_versions
 WHERE document_id = %s
 ORDER BY version_no DESC
"""


def _check_sha256(value: str) -> str:
    """校验并归一化 SHA-256 十六进制串。

    为什么要校验而不是直接拿去比对：哈希大小写写错、少一位、多一个换行，
    在下游的表现是"没匹配上"，于是被判成 updated 并新建一个版本。整条链路
    不报任何错，只是版本表悄悄多一行、库里的可检索内容变成两份——正是
    AC-03 要防的事。在入口把这三种可能爆掉，比事后查便宜得多。
    """
    if not isinstance(value, str):
        raise TypeError(f"content_sha256 必须是 str，收到 {type(value).__name__}")
    sha = value.strip().lower()
    if len(sha) != 64 or not set(sha) <= _HEX_DIGITS:
        raise ValueError(
            f"content_sha256 不是合法的 SHA-256 十六进制串（长度 {len(sha)}）：{value!r}"
        )
    return sha


def decide(conn, document_id: str, content_sha256: str) -> Decision:
    """判断这份内容对这个文档来说是 new / unchanged / updated。

    参数
    ----
    conn             外部传入的连接（见文件头约定 A/B/C：不 commit、不开事务）
    document_id      2A 已建好的 documents.id，必须合法 UUID
    content_sha256   content_sha256() 的输出；大小写不敏感，格式不合法直接抛

    三条设计取舍，都是踩过坑才定下来的：

    1. **一条 SQL 取全部版本，在 Python 里判定。**
       拆成"查匹配"和"查最大号"两条语句时，READ COMMITTED 下两条各自看一个
       快照，并发导入可能算出 max=3 的同时匹配到 v4，然后插入 v4 撞唯一键。
       一条语句至少保证匹配结果和最大号来自同一时刻。版本数量是个位数，
       全取回来的成本可以忽略。

    2. **只要哈希命中就返回 unchanged，不看状态。**
       状态不是判定依据，是给调用方的附加信息。"内容有没有变"是事实问题，
       "上次处理成没成功"是流程问题，混在一起就会出现这种错误逻辑：因为上次
       失败了，所以判成 updated，于是再建一个同内容的 v2——AC-03 当场破。
       正确做法是返回 unchanged + is_settled=False，让 2A 复用原版本重试。

    3. **不检查 documents.deleted_at。**
       删除语义属于 2A：他决定一个已删除的文档是否允许重新导入。我在判定里
       掺一脚，就会出现"我认为已删除、他认为可恢复"的两套口径。这条写进
       已知限制，不是遗漏。

    并发说明：本函数只读，不加锁。两个请求同时判成 new、同时插 v1 时，
    第二个会撞 UNIQUE (document_id, content_sha256)，由 2A 捕获后当作
    unchanged 处理——这一层我替不了他，因为版本是他插的。
    """
    sha = _check_sha256(content_sha256)

    # row_factory 显式指定 tuple_row：conn 由调用方创建，他可能设了 dict_row，
    # 那样下面按位置取列会直接炸。这里只依赖自己声明的取行方式。
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(_DECIDE_SQL, (document_id,))
        rows = cur.fetchall()

    if not rows:
        return Decision(status="new")

    latest_no = max(row[1] for row in rows)

    for ver_id, ver_no, parse_status, row_sha in rows:
        if row_sha == sha:
            return Decision(
                status="unchanged",
                version_id=ver_id,
                version_no=ver_no,
                parse_status=parse_status,
            )

    return Decision(status="updated", version_id=None, version_no=latest_no)


# ==============================================================================
# 片段写入
# ==============================================================================

# 本函数只认这三个切分参数。
#
# 为什么是 dict 而不是新造一个 ChunkConfig 类：index_migration.config_fingerprint(cfg)
# 对整个 dict 做 sha256，同一份 cfg 既要算指纹又要拿去切分。多造一个类型，调用方
# 就得维护两份等价的参数，两份迟早不同步——而"指纹说规则变了、实际切分没变"
# 这种不一致，没有任何地方会报错。
_CHUNK_KEYS = ("max_chars", "overlap", "min_chars")

# "当前这套规则"的默认值。真实链路由 document_versions._index_new_version
# 显式传它给 index_version()；index_version 自己不给默认值，就是为了让
# "忘了传"变成 TypeError 而不是静默用这组数。
# ⚠️ 改这三个数等于改所有新文档的切分口径。正确做法是新建一代（G2），
#    不是改这个常量——改了它，历史片段和它就不是同一套规则，却还挂在同一个
#    config_fingerprint 下。
DEFAULT_CHUNK_CFG: dict[str, int] = {
    "max_chars": DEFAULT_MAX_CHARS,
    "overlap": DEFAULT_OVERLAP,
    "min_chars": DEFAULT_MIN_CHARS,
}

_INSERT_CHUNK_SQL = """
INSERT INTO indexed_chunks
       (generation_id, document_version_id, chunk_no, content, source_position)
VALUES (%s, %s, %s, %s, %s)
ON CONFLICT (generation_id, document_version_id, chunk_no) DO NOTHING
"""


class IndexWriteError(RuntimeError):
    """这次写入不具备落库条件——不是 SQL 报错，是前置条件不成立。

    为什么继承 RuntimeError 而不是 ValueError：ValueError 的语义是"你给我的
    参数格式不对"，而这里的情况是"参数格式没问题，但跑出来的东西不该进库"
    （一片都没切出来、片号口径被破坏）。两者给调用方的信号不同：前者让他改
    调用代码，后者让他先查数据/切分配置。
    """


def index_version(
    conn,
    *,
    generation_id: str,
    document_version_id: str,
    parsed_text: str,
    filename: str,
    cfg: Mapping[str, int] | None,
) -> int:
    """把一份文档的全文切成分片，写进 indexed_chunks，返回**实际写入行数**。

    ============================================================================
    它在哪一步
    ============================================================================
    2A 的导入链路里，我是第 4 步：

        ① 收文件 → 解码成 str（parsed_text）
        ② normalize + content_sha256 → decide() 判 new / unchanged / updated
        ③ 插 document_versions，拿到 document_version_id
        ④ >>> index_version() <<<           ← 这一步
        ⑤ 改 parse_status、动 current_version_id 指针
        ⑥ commit

    所以本函数**只消费已存在的 generation_id 与 document_version_id**。
    两个 ID 都是 2A / 代次脚本建的，我一个都不建——建了就是两套 ID 口径，
    交接① 当天就断。

    ============================================================================
    参数
    ============================================================================
    generation_id        要写进哪一代索引（G1 或 G2）。行必须已存在，靠外键兜住。
    document_version_id  要写哪个版本的内容。行必须已存在，同样靠外键。
    parsed_text          **原始解码文本**，不是 normalize() 之后的结果。
                         片段的 char_start/char_end 是相对这个字符串算的；
                         传规范化文本进来，偏移就和用户手里的原文件错位，
                         引用会指到别的段落，而且不报任何错。
    filename             不是用来存文件名的。parse_text 靠扩展名判断 TXT / MD，
                         其余格式抛 UnsupportedFormat。这是它唯一的用途。
    cfg                  切分参数 dict（max_chars / overlap / min_chars）。
                         必传、不给默认值：忘了传而静默拿 400/50 默认值，
                         正是"你以为换了规则、其实没换"的那类事故。

    ============================================================================
    六条设计取舍（每条都对应一个会静默出错的写法）
    ============================================================================
    1. **切分调 chunking.split()，不在这里自己按长度切。**
       位置恒等式、句末回退、覆盖率已经在 chunking.py 里被 31 条测试锁住。
       在这里重写一遍等于开第二套口径，两套口径迟早不一致，而症状只是
       "某段内容检索不到"。

    2. **先切完再碰库。**
       切分是纯函数，空文本 / 格式不支持 / Block 区间越界全在 0 次 IO 内爆掉。
       反过来先插后切，就会出现"写进去一半才发现切不动"——那些半截片段只能
       靠调用方回滚，而调用方可能已经把异常吞了。

    3. **幂等靠唯一键，不靠"先查再插"。**
       先 SELECT 再 INSERT 是 TOCTOU：两个并发请求都查不到、都去插，第二个
       照样撞键报错。ON CONFLICT (generation_id, document_version_id, chunk_no)
       DO NOTHING 把"重跑"变成"无事发生"。
       注意幂等边界是 (代次, 版本)：同一个版本在 G1 与 G2 各有一份片段，
       那不是重复，是两套规则各建一次。

    4. **"写 0 行"不是失败。**
       旧骨架写的是"写完数一次、为 0 则抛"，但同一份骨架的完成判据又要求
       "连续 ingest 两次，第二次返回 0"——两条互斥。0 行有三个来源：

           切分结果为空（空文本 / 全空白）       → 必须抛，见下
           该版本在该代次已经写过（重跑）         → 正常返回 0，这就是幂等
           片号与已有片段部分重叠                → 0 < 写入 < N，见 _check_chunk_numbers

       所以判据挂在**切分结果**上，不挂在写入行数上：写入 0 行有两种完全相反的
       原因，用同一个反应去处理必然错一头。

    5. **片号必须是 1..N 连续唯一，写库前本地自证。**
       编号重复时 ON CONFLICT DO NOTHING 会把后来那条静默丢掉：不报错，只是
       返回行数少一条，库里永久缺一段内容。

    6. **不 commit、不建事务、不判权限、不写 parse_status、不动指针。**
       提交权在 2A（他要在同一个事务里改状态和指针）。中途抛异常时 PostgreSQL
       会把整个事务置为 aborted，后续 COMMIT 会被拒并回滚——所以"写了一半"
       不可能落库，这一层不用我再加 SAVEPOINT。

    ============================================================================
    异常
    ============================================================================
    TypeError            parsed_text 不是 str / cfg 不是 Mapping / 参数类型不对
    ValueError           generation_id 或 document_version_id 不是合法 UUID
    EmptyDocument        parsed_text 里没有可解析内容（来自 parsing 层）
    UnsupportedFormat    filename 的扩展名不在 TXT / MD 之内（来自 parsing 层）
    ChunkingError        切分参数越界、Block 区间越出文本（来自 chunking 层）
    IndexWriteError      切分结果为空 / 片号不是 1..N 连续唯一（本模块）
    psycopg.Error        两个 ID 在库里不存在（外键），或连接已在 aborted 状态

    已知限制（写进 02 文档 §8 L9）：**不校验 cfg 与 index_generations.config_fingerprint
    是否一致。** 传一份 max_chars=300 的 cfg 去填一个指纹按 400 算出来的代次，
    本函数不会拦。理由：校验要多一次 SELECT，而且一致性本来就该由"用同一份 cfg
    算指纹、又用它建代次"的调用方保证（scripts/switch_generation.py 就是这么写的）。
    """
    _check_uuid(generation_id, "generation_id")
    _check_uuid(document_version_id, "document_version_id")

    if not isinstance(parsed_text, str):
        raise TypeError(
            f"parsed_text 必须是已解码的文本（str），收到 {type(parsed_text).__name__}；"
            "字节请先 decode，编码判断不归 2B"
        )

    params = _chunk_params(cfg)

    blocks = parse_text(parsed_text, filename)
    chunks = split(blocks, parsed_text, **params)

    if not chunks:
        # 这条守的是"成功但零片段"：接口返回 0，2A 把 parse_status 记成 ready，
        # 于是这份文档显示"已处理"，检索永远查不到它，也没人会发现。
        raise IndexWriteError(
            f"切分结果为空：解析产出 {len(blocks)} 个块，切分一片都没切出来。"
            "空代次 / 空版本绝不能落库，否则状态显示成功而内容检索不到"
        )

    _check_chunk_numbers(chunks)

    # source_position 列是 TEXT 不是 JSONB（001_init.sql 第 113 行），必须自己序列化。
    # ensure_ascii=False：章节名是中文，转成 \uXXXX 后 psql 里没法肉眼看。
    # section 为 None 时存 JSON null，不存空串——空串会让"不属于任何章节"和
    # "章节名恰好为空"两种语义混成一种。
    rows = [
        (
            generation_id,
            document_version_id,
            chunk.chunk_no,
            chunk.content,
            json.dumps(chunk.source_position, ensure_ascii=False),
        )
        for chunk in chunks
    ]

    with conn.cursor() as cur:
        cur.executemany(_INSERT_CHUNK_SQL, rows)
        written = cur.rowcount

    # 实测口径（psycopg 3 + PostgreSQL 17，TEMP 表验证过）：
    # ON CONFLICT DO NOTHING 下 executemany 的 rowcount 是**真实插入行数**，
    # 首次 5 条返回 5、完全重复返回 0、5 条里 2 条冲突返回 3。
    # 所以不需要自己逐行累加，也不需要 returning=True 的 nextset 循环。
    if written:
        _embed_chunks(conn, generation_id, document_version_id, chunks)
    return int(written)


# Day02 遗留 N4：片段向量。写在切片之后、同一个事务里——事务回滚时向量和片段一起消失，
# 不会出现"片段没了向量还在"的孤儿。
# 向量化失败**不算入库失败**：片段照常写入、版本照常 ready，只是这些片段暂时没有向量，
# hybrid 检索对它们自动只走字面分支；之后可用 scripts/backfill_embeddings.py 补。
_UPDATE_EMBEDDING_SQL = """
UPDATE indexed_chunks
   SET embedding = %s::vector
 WHERE generation_id = %s
   AND document_version_id = %s
   AND chunk_no = %s
"""


def _embed_chunks(conn, generation_id: str, document_version_id: str, chunks) -> int:
    """给刚写入的片段补向量，返回写入的向量数；未启用或失败返回 0，不抛。"""
    from app.services import embedding  # 延迟导入：关着的时候不加载 urllib 相关逻辑

    if not embedding.is_enabled():
        return 0
    vectors = embedding.embed_texts([chunk.content for chunk in chunks])
    if vectors is None:
        return 0
    with conn.cursor() as cur:
        cur.executemany(
            _UPDATE_EMBEDDING_SQL,
            [
                (json.dumps(vector), generation_id, document_version_id, chunk.chunk_no)
                for chunk, vector in zip(chunks, vectors, strict=True)
            ],
        )
        return int(cur.rowcount)


# ==============================================================================
# 删除清理：2A 删除四步的第 ② 步（T3-18）
# ==============================================================================

# 只按 document_version_id 的来路删，**不带 generation_id 过滤**。
# 带上它就成了"只删当前代次"：G1 里的片段还留着，回滚一次内容全回来，
# 那正是 AUTH-10 要防的"删了还能搜到"。
_DELETE_DOC_CHUNKS_SQL = """
DELETE FROM indexed_chunks
 WHERE document_version_id IN (
       SELECT id FROM document_versions WHERE document_id = %s
 )
"""


def delete_document_chunks(conn, document_id: str) -> int:
    """删掉一份文档在**所有代次、所有版本**里的片段，返回删除行数。

    为什么按 document_id 而不是 (document_id, generation_id)
    ------------------------------------------------------
    代次是可增殖的（今天 G1/G2，换规则就有 G3）。要求调用方逐代传参，
    等于每加一代都要改删除代码——漏一次就留下一份"已删但可检索"的片段。
    从 documents → document_versions → indexed_chunks 一路顺着外键删，
    新增多少代次都自动覆盖。这也是 09 文档 T3-18 的硬要求。

    为什么文档不存在也返回 0 而不抛
    ------------------------------
    删除路径必须可重入：2A 重试、先软删文档后清片段、脚本补跑，都会调第二次。
    第二次返回 0 是正常结果，不是错误。代价是传错 UUID 也静默返回 0，
    所以调用方该自己断言"删之前有、删之后为 0"（02 文档 L14）。

    为什么不检查文档是否已软删
    --------------------------
    软删（deleted_at 非空）正是要清片段的场景之一，检查反而会把该删的挡掉。

    约定
    ----
    不提交、不开事务、不写 documents / document_versions / sources ——
    只动 indexed_chunks 一张表，提交权归调用方（约定 B）。

    异常
    ----
    ValueError  document_id 不是合法 UUID（本地报清楚，不等 PostgreSQL 的模糊错误）
    """
    _check_uuid(document_id, "document_id")

    with conn.cursor() as cur:
        cur.execute(_DELETE_DOC_CHUNKS_SQL, (document_id,))
        return int(cur.rowcount)


# 交接① 的回传状态 → 可读原因。**只是文案字典**：本模块不把它写进
# document_versions.parse_status（契约 B1 第 3 条，落库动作归 2A）。
# 单独定成常量而不是散在分支里，是为了让 2A 能直接 import 去渲染页面提示，
# 也为了测试能逐条断言"每个状态都有话可说"。
#
# 现状（2026-12-04）：本模块当前**没有**任何地方引用它——曾经唯一的消费者
# process_version() 已删除，真实链路改由
# app/services/ingestion_service.py::run_ingestion → document_versions._index_new_version
# 承担。字典本身保留，因为它是 2A 落库时写 error_message 要用的文案来源
# （见 Day02/09-版本处理交接单.md），删掉等于把 5 条中文文案散回各处。
# 若后续确认无人使用，可以连这张表一起删——它不含任何逻辑，删除零风险。
FAILURE_REASONS = {
    "unsupported_format": "文件格式暂不支持（当前支持 TXT / Markdown / PDF / DOCX / HTML）",
    "empty_content": "文档没有可索引的正文内容（PDF 可能是扫描件，需要 OCR）",
    "corrupted_file": "文件解析失败，内容可能已损坏或编码异常",
    "encrypted_file": "文件已加密，请先解除密码再导入",
    "indexing_failed": "内容切分或写入索引时失败，请重试",
}


# ---------------------------------------------------------------------------
# 写入前的本地校验
# ---------------------------------------------------------------------------


def _check_uuid(value: str, name: str) -> str:
    """确认 ID 是可解析的 UUID 字符串。

    为什么在本地校验而不是等数据库报：传 "v1" / "gen-g2" 这类测试标签进来时，
    PostgreSQL 只会说 `invalid input syntax for type uuid`，不告诉你是哪个参数。

    它**不能**发现的是"两个 UUID 实参写反"——两边都是合法 UUID，本地无从判断。
    那种错由外键拦住：把 version_id 塞进 generation_id 列，index_generations
    里找不到这一行，立刻违反外键。
    """
    if not isinstance(value, str):
        raise TypeError(f"{name} 必须是 str，收到 {type(value).__name__}")
    try:
        uuid.UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"{name} 不是合法 UUID：{value!r}") from exc
    return value


def _chunk_params(cfg: Mapping[str, int] | None) -> dict[str, int]:
    """从 cfg 里取三个切分参数，缺的回落默认值，其余键忽略。

    为什么忽略未知键而不是拒绝：config_fingerprint(cfg) 对整个 dict 做哈希，
    同一份 cfg 里还可能有 embedding_model / schema_version 这类与切分无关、
    但必须进指纹的键。为了切分去拒绝它们，调用方就得把一个 dict 拆两个，
    而"拆漏一项"的后果是指纹和实际切分各说一套，比现在这个宽松更危险。

    代价说清楚：键名拼错（写成 max_char）不会报错，只会静默用默认值。
    这就是 02 文档 §8 L9 记下的那条限制的另一半。
    """
    if cfg is None:
        return dict(DEFAULT_CHUNK_CFG)

    if not isinstance(cfg, Mapping):
        raise TypeError(
            f"cfg 必须是 dict / Mapping，收到 {type(cfg).__name__}；"
            '例如 {"max_chars": 400, "overlap": 50, "min_chars": 80}'
        )

    params = dict(DEFAULT_CHUNK_CFG)
    for key in _CHUNK_KEYS:
        if key not in cfg:
            continue
        value = cfg[key]
        # bool 是 int 的子类：cfg={"overlap": True} 必须拦住，否则 True 当 1 用，
        # 重叠从 50 字变成 1 字，切分结果大变而没有任何提示。
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError(f"cfg[{key!r}] 必须是 int，收到 {type(value).__name__}")
        params[key] = value

    return params


def _check_chunk_numbers(chunks: list[Chunk]) -> None:
    """片号必须是 1..N 的连续序列，逐个位置比对。

    为什么这条不能交给数据库：唯一键是 (generation_id, document_version_id,
    chunk_no)。片号重复时，ON CONFLICT DO NOTHING 会把后来那条**静默丢掉**——
    不报错，只是返回行数比 chunks 少，库里从此永久缺一段内容。

    为什么用逐位比对而不是 `len(set(numbers)) == len(numbers)`：后者只能发现重复，
    发现不了跳号（1,2,4 也是"唯一"的），而跳号同样意味着有内容没写进去。
    """
    for index, (got, want) in enumerate(
        zip(chunks, range(1, len(chunks) + 1)), start=1
    ):
        if got.chunk_no != want:
            raise IndexWriteError(
                f"第 {index} 片的 chunk_no 是 {got.chunk_no}，应为 {want}。"
                "片号重复或跳号会让 ON CONFLICT DO NOTHING 静默吞掉片段，"
                "返回行数会比实际内容少"
            )
