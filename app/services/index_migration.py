"""索引代次迁移：G1 → G2 的构建、校验、激活与回滚。

================================================================================
这个文件是谁的
================================================================================
负责人：成员三（与成员二共同负责"索引迁移"这件交付，代码落在我这里）
契约依据：docs/Day02/00-波次0契约对齐.md §2 B2（两套编号）、B5（切换只做服务层校验）、
          §5 议题四（不加数据库外键）
任务卡：T12 + Day2 增量（索引迁移、双代次切换与回滚）
开发计划：09-成员三-开发计划.md 阶段 3（T3-12～T3-16）

================================================================================
这个文件负责什么
================================================================================
把"按哪套规则建的索引"这件事做成可切换、可回滚、失败不伤线上的东西。

一句话区分两套编号（评审必问，答错就是没懂）：
    换内容 = 新版本（document_versions.version_no，v1 → v2）
    换规则 = 新代次（index_generations.generation_no，G1 → G2）
    切分参数、向量模型、索引 schema 指纹三者任一变化 → 新代次。

核心机制只有一句：G2 在 status='building' 期间，knowledge_bases.active_generation_id
一个字节都不动。所以构建失败时线上读的还是 G1，"失败不影响服务"不是靠回滚实现的，
而是靠"根本没切过"实现的。

================================================================================
状态机（只能走这五个值，DDL 的 CHECK 约束写死了）
================================================================================
    building --validate 通过--> ready --activate--> active
       |                                            |
       +--构建/校验失败--> failed          （被新代次替换后）--> retired

    building : 正在写片段，线上不可见
    ready    : 片段齐了、校验过了，可以激活
    active   : 当前被 knowledge_bases.active_generation_id 指向
    retired  : 曾经 active，保留着，可回滚
    failed   : 构建失败，永不可激活（片段可留可清，但绝不参与检索）

================================================================================
三条硬约定（与 indexing.py 完全一致）
================================================================================
A. 接收外部 conn，不自己 get_db()
B. 不 commit —— 提交由调用方（路由或 scripts/switch_generation.py）做
C. 不判权限 —— 激活/回滚需要 admin（契约 A3），在调用处 require(...) 判，
   不塞进本模块，否则又多一处角色逻辑

================================================================================
必须做的四项校验（写 activate 之前先写 validate，顺序不能反）
================================================================================
1. 片段数 > 0 —— 0 片意味着切分崩了或内容为空，这种代次绝不能上线
2. 归属校验 —— 所有 document_version_id 都属该 kb 下的文档（join documents）
   防串库：把 A 库的片段挂进 B 库的代次，检索就会跨区泄露
3. 覆盖面校验（强口径）—— 该 kb 下未删除、当前版本解析成功的文档，G2 都必须有片段。
   只跟 G1 对账的话，"从 G1 就漏了的文档"永远查不出来
4. 抽样位置校验 —— 等距 5 片，json.loads(source_position) 是 dict、偏移是真 int、
   0 <= char_start < char_end，且 char_end - char_start == char_length(content)

任一不过：清掉这一代的片段 + 置 failed，再抛 ValidationError（废掉的代次不可修复，
唯一出路是建新代次——这是"要么全对要么什么都不是"的代价）。

activate 的服务层校验（议题四：DB 层没有外键，全靠这里）：
    index_generations.kb_id == 目标 kb_id  且  status == 'ready'
    → 旧 active 置 retired、新置 active、更新 pointer，三步同一事务

================================================================================
接口实现进度
================================================================================
已实现（见文件末尾"实现"分隔线以下）：
    config_fingerprint(cfg) -> str
        sha256(json.dumps(cfg + 内置 _CHUNKER_VERSION, sort_keys=True))[:16]

    start_generation(conn, kb_id, fingerprint) -> str
        一条 INSERT...SELECT 建 status='building'；已有 building 时拒建。

    fill_generation(conn, gen_id, items, *, cfg=None) -> int
        锁行 → 逐条调 indexing.index_version（每个文档一个 SAVEPOINT）→
        出错回滚该文档、把整代置 failed、原样抛出。

    validate_generation(conn, gen_id) -> None
        锁行 → 四项检查 → 全过置 ready；任一不过则清片段 + 置 failed（M3-05）

    activate_generation(conn, kb_id, gen_id) -> None
        锁 kb 行 → 锁代次行 → 旧 active 退休 → 新 active → 改指针（M3-05）

仍为骨架（实现见后续提交；此刻故意留空，避免半成品通过测试）：
    def rollback_generation(conn, kb_id, target_gen_id) -> None: ...   # M3-06

================================================================================
五态状态机：每条边归谁（别越界，也别漏）
================================================================================
    (新建) ──> building          start_generation 的 INSERT 直接带  M3-04
    building ──> failed          fill_generation 的出错路径          M3-04
    building ──> ready           validate_generation               M3-05
    ready ──> active             activate_generation               M3-05
    旧 active ──> retired         activate_generation               M3-05
    retired ──> active           rollback_generation               M3-06

DDL 的 CHECK 已经把 5 个值写死，加不了新状态，也不打算加。
不写通用 transition(from, to)：5 值 6 边，通用函数最后会变成"谁都能改状态"
的后门。每条边由拥有它的函数用条件 UPDATE（WHERE status IN (...)）+ rowcount
判定，本身就带乐观并发检查。

================================================================================
今天必须承认的三个限制（写进 02 文档，不当 bug 藏）
================================================================================
1. document_versions 只有 content_sha256，没有正文列。
   → G2 重建时拿不到"原文全文"，只能由调用方显式传入文本。
   → 全库重建依赖 parsed_text 加列（B4），需要成员二同意，我不擅自动表。
2. 回滚 ≠ 恢复内容。切回 G1 后读到的是 G1 时期的片段（v1 的口径），
   不是"把 v2 的内容倒退回去"。这是诚实说明，不是缺陷掩盖。
3. 契约 D1 的九条路径里没有"切换代次"的 HTTP 入口。
   → 今天用 scripts/switch_generation.py + 测试调用，不擅自加第 10 条接口。

================================================================================
完成判据
================================================================================
□ 改 max_chars 400→300 指纹变；同一 dict 换键顺序指纹不变
□ G2 建完 status='building'，G1 仍 active，检索结果不变
□ 构建中途抛异常 → G2 'failed'，active_generation_id 仍是 G1，检索照常
□ 校验不过 → 拒绝激活
□ 给一个别的 kb 的 gen_id → 抛异常且 pointer 未变
□ 回滚后指针切回 G1、片段一行没少；目标一片都没有时拒绝
  AUTH-11 的 403/404 不在本模块：这里只证到数据层——已删文档的片段被
  delete_document_chunks 在所有代次删光，回滚不可能把它复活。断言归成员四/五。

================================================================================
TODO
================================================================================
[x] T3-12 config_fingerprint
[x] T3-13 start_generation + fill_generation（building 期间不碰 pointer）
[x] T3-14 validate_generation（四项）+ activate_generation（服务层校验）
[x] T3-15 rollback_generation（retired→active）+ 失败路径两个测试
[ ] T3-16 scripts/switch_generation.py（--build / --to / --rollback）
[ ] AUTH-11 数据构造说明交给成员四/五，断言由测试负责

本文件 2026-12-01 20:20 建立骨架；22:25 补上指纹、建代次、填充；
22:40 补上校验与激活（building→ready、ready→active、旧 active→retired）；
2026-12-02 10:10 补上回滚（retired→active），切换逻辑抽成 _switch_to 共用。
五态六条边至此全部落地；只剩 T3-16 的脚本。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Iterable, Mapping
from contextlib import contextmanager

from psycopg.pq import TransactionStatus
from psycopg.rows import tuple_row

from app.services.indexing import SUCCESS_PARSE_STATUSES, index_version

__all__ = [
    "GenerationStateError",
    "ValidationError",
    "config_fingerprint",
    "start_generation",
    "fill_generation",
    "validate_generation",
    "activate_generation",
    "rollback_generation",
]


class GenerationStateError(RuntimeError):
    """代次的当前状态不允许这个操作。

    为什么不是 ValueError：入参格式没问题，是"这一代现在不能这么动"
    （已经有一代在 building、这一代已经 ready 了却在被重新填）。前者让调用方
    改代码，后者让调用方去看状态——信号不同。

    为什么不抛 psycopg 的错误：数据库层面根本没有约束拦得住"往 active 代次里
    继续写片段"，DDL 的 CHECK 只管值域，不管迁移。这条防线只能靠应用层。
    """


# ==============================================================================
# 指纹
# ==============================================================================

# 切分算法版本。**改了 chunking.py 的切分语义就 +1。**
#
# 不加这个数字的后果：代码逻辑变了、cfg 参数没变 → 指纹不变 → 不新建代次 →
# 同一代里混着两套规则切出来的片段，而没有任何地方会报错。
#
# 为什么不从 chunking.py 自动算一个哈希：那样"改一行注释/改个变量名"都可能
# 让指纹变，代次会莫名其妙增殖。语义变没变必须由人判断后手写。
_CHUNKER_VERSION = 1

# 混进指纹时用的键名。cfg 里出现同名键直接抛——两个来源打架时必须炸，
# 不能悄悄用其中一个覆盖另一个，否则"指纹到底算了什么"就说不清了。
_CHUNKER_VERSION_KEY = "_chunker_version"

_FP_ALPHABET = frozenset("0123456789abcdef")


def config_fingerprint(cfg: Mapping) -> str:
    """把一份"规则配置"压成 16 位十六进制指纹。

    参数
    ----
    cfg  切分参数 + 与规则有关的一切（embedding 模型、维度、schema 版本……）。
         不要求全是标量，嵌套 dict/list 都行，但必须是 JSON 能表达的类型。

    三条设计取舍
    ------------
    1. **sort_keys=True。** 同一份配置换个键顺序，指纹必须不变。否则调用方
       每换一种构造方式就"规则变了"，代次无限增殖，而实际上什么都没改。
    2. **separators=(",", ":")。** 不要 json.dumps 默认的 ", " 与 ": "——
       指纹只该由内容决定，不该由某个库版本的默认格式决定。显式写死之后，
       别人拿 JS/Go 重算也能对上。
    3. **内置 `_CHUNKER_VERSION`，不只哈希入参。** 改代码不改参数时，
       纯哈希入参会给出同一个指纹，于是新规则被当成旧规则，不建新代次。
       代价是这个常量要人手工维护，写在上面了。

    返回
    ----
    16 位小写 hex（64 bit）。够用：一个知识库一辈子的代次是个位数。

    异常
    ----
    TypeError   cfg 不是 Mapping，或含 JSON 表达不了的值（如 set）
    ValueError  cfg 里已带保留键 `_chunker_version`
    """
    if not isinstance(cfg, Mapping):
        raise TypeError(
            f"cfg 必须是 dict / Mapping，收到 {type(cfg).__name__}；"
            '例如 {"max_chars": 400, "overlap": 50, "min_chars": 80}'
        )
    if _CHUNKER_VERSION_KEY in cfg:
        raise ValueError(
            f"cfg 里不允许出现保留键 {_CHUNKER_VERSION_KEY!r}："
            f"切分算法版本由本模块的 _CHUNKER_VERSION 提供（当前 {_CHUNKER_VERSION}），"
            "两个来源同时存在会让指纹到底算了什么说不清"
        )

    payload = dict(cfg)
    payload[_CHUNKER_VERSION_KEY] = _CHUNKER_VERSION

    try:
        blob = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
        )
    except (TypeError, ValueError) as exc:
        raise TypeError(
            f"cfg 无法序列化成 JSON：{exc}。"
            "值只能是 str / int / float / bool / None / list / dict"
        ) from exc

    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ==============================================================================
# 建代次
# ==============================================================================

# 一条语句同时算号与插入。
#
# 为什么不用"先 SELECT max(generation_no) 存到变量、再 INSERT"：
# 两条语句在 READ COMMITTED 下各看一个快照，两个并发调用会算出同一个号。
# 一条语句至少保证 max 与插入来自同一时刻。
#
# 但一条语句也**不能**杜绝并发：两个事务同时执行，仍然会算出同一个号，
# 第二个撞 UNIQUE (kb_id, generation_no)。真正的兜底是那个唯一键——
# 撞了就抛，由调用方重试。建代次是低频手工操作，写重试循环只会掩盖真 bug。
#
# 注意 COALESCE：聚合查询在没有 GROUP BY 时即使零行也返回一行，
# 所以第一个代次能算出 COALESCE(NULL,0)+1 = 1，不需要特判"这是第一代"。
_INSERT_GENERATION_SQL = """
INSERT INTO index_generations (kb_id, generation_no, config_fingerprint, status)
SELECT %s, COALESCE(MAX(generation_no), 0) + 1, %s, 'building'
  FROM index_generations
 WHERE kb_id = %s
RETURNING id::text
"""

_COUNT_BUILDING_SQL = """
SELECT count(*) FROM index_generations WHERE kb_id = %s AND status = 'building'
"""


def start_generation(conn, kb_id: str, fingerprint: str) -> str:
    """为某个知识库新建一代索引，状态 `building`，返回新代次的 id。

    这一代建出来的时候，`knowledge_bases.active_generation_id` **一个字节都不动**。
    "构建失败不影响线上"不是靠回滚实现的，而是靠"根本没切过"实现的。

    为什么要拒绝"已有 building 代次"
    --------------------------------
    同一 kb 同时存在两个 building 时，后面每个问题都没有唯一答案：
    片段该往哪一代写、谁先 ready、切换时另一代算什么状态。拒绝比事后解释便宜。
    今天用应用层查一次（一个 SELECT）；更硬的做法是加部分唯一索引
    `UNIQUE (kb_id) WHERE status='building'`，那要改 001_init.sql，需组内同意，
    本次不动表。

    异常
    ----
    TypeError             kb_id 不是 str
    ValueError           kb_id 不是合法 UUID，或 fingerprint 不是 16 位 hex
    GenerationStateError 该 kb 已有一代在 building
    psycopg.Error        kb 不存在（外键），或并发的第二个调用撞了
                         UNIQUE (kb_id, generation_no)
    """
    _check_uuid(kb_id, "kb_id")
    fp = _check_fingerprint(fingerprint)

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(_COUNT_BUILDING_SQL, (kb_id,))
        if cur.fetchone()[0]:
            raise GenerationStateError(
                f"知识库 {kb_id} 已有一代索引处于 building："
                "要么等它 ready/failed，要么先把它清掉，不能在构建中再开一代"
            )

        cur.execute(_INSERT_GENERATION_SQL, (kb_id, fp, kb_id))
        return cur.fetchone()[0]


# ==============================================================================
# 填充片段
# ==============================================================================

_SELECT_FOR_FILL_SQL = """
SELECT status FROM index_generations WHERE id = %s FOR UPDATE
"""

_MARK_FAILED_SQL = """
UPDATE index_generations SET status = 'failed'
 WHERE id = %s AND status = 'building'
"""


def fill_generation(
    conn,
    gen_id: str,
    items: Iterable[tuple[str, str]],
    *,
    cfg: Mapping | None = None,
) -> int:
    """把一批文档切好的片段全部写进指定代次，返回累计写入行数。

    参数
    ----
    gen_id  目标代次，必须存在且 `status='building'`
    items   `[(document_version_id, parsed_text), ...]`
            文本由**调用方**提供，本函数不去库里取全文——`document_versions`
            只有 content_sha256，没有正文列（02 文档 L1）。全库重建要等加
            `parsed_text` 列（B4，需成员二同意），今天不擅自改表。
    cfg     切分参数，原样传给 `index_version`

    为什么 filename 统一传 ""
    ------------------------
    `index_version` 要 filename 只为判断格式（pdf 等抛 UnsupportedFormat）。
    md 与 txt 在 parsing 层走的是同一条扫描逻辑，扩展名不影响解析结果，
    所以传空串不会切出不一样的东西。代价说清楚：**这里丢掉了"遇到 pdf 直接
    拒绝"那层保护**。今天拿不到 pdf 文本（解析层就不支持），暂时无害。

    三条设计取舍
    ------------
    1. **开头 `SELECT ... FOR UPDATE`，不是裸 SELECT。**
       构建期间如果别人把这一代 activate 了，片段会继续往一个"已上线"的代次里
       写，而检索可能已经开始读它。行锁让 fill 与 activate 串行。
       副作用：锁持到事务结束，构建期间 activate 会阻塞——这正是想要的。

    2. **整段包在一个 SAVEPOINT 里。**
       不包的话，任意一条 SQL 出错都会把事务置成 aborted，接下来的
       `UPDATE ... SET status='failed'` 直接报 `InFailedSqlTransaction`——
       "构建失败要标记 failed"这条需求当场做不到。SAVEPOINT 回滚之后连接
       立刻恢复可用。

       为什么不是"每个文档一个 SAVEPOINT"（原方案）：那样失败前成功的那些
       文档的片段会留下来，可这一代马上要被标成 failed、**永远不会被激活**，
       留下的片段既检索不到、又白占地方，还让"这代到底建全了没有"更难查。
       整段一个 SAVEPOINT = 一次调用内全或无；跨批次的原子性由调用方负责
       （分批 commit 时，每批各自全或无）。

    3. **出错就把整代置 `failed`，不是跳过坏文档继续。**
       一个代次要么是"按同一套规则建全了"，要么什么都不是。跳过一份文档继续
       建出来的代次，片段数是少了，但没有任何标记能说明它不完整——校验
       （M3-05）也查不出来。

    ⚠️ **失败状态要落库，调用方必须 commit。** 本函数不提交（约定 B）。
    出错时它在事务内把 status 改成 failed 再抛；调用方 `rollback()` 会让这个
    failed 一起消失、代次回到 building。脚本的正确写法是：
        try: fill_generation(...); conn.commit()
        except: conn.commit()   # 保留 failed 标记；片段写入已被 SAVEPOINT 回滚
    这条由 `test_failed_status_needs_commit_to_persist` 固定住。

    异常
    ----
    LookupError          代次不存在
    GenerationStateError 代次不是 building（ready/active/retired/failed 都不许再填）
    TypeError            items 的某项不是二元组
    + index_version 会抛的一切（空文档、格式不支持、切分参数越界、片号异常）
    """
    _check_uuid(gen_id, "generation_id")

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(_SELECT_FOR_FILL_SQL, (gen_id,))
        row = cur.fetchone()

    if row is None:
        raise LookupError(f"代次不存在：{gen_id}")

    if row[0] != "building":
        raise GenerationStateError(
            f"代次 {gen_id} 的 status 是 {row[0]!r}，只有 building 才允许填充。"
            "往 ready/active 的代次里补片段，会让已校验的那份悄悄变样"
        )

    total = 0
    try:
        # 一个 SAVEPOINT 包住整批：任何一条失败，本次调用写进去的片段全部回滚，
        # 而连接仍然可用，下面的 UPDATE 才发得出去。
        with _savepoint(conn):
            for item in items:
                version_id, text = _unpack_item(item)
                total += index_version(
                    conn,
                    generation_id=gen_id,
                    document_version_id=version_id,
                    parsed_text=text,
                    filename="",
                    cfg=cfg,
                )
    except Exception:
        with conn.cursor() as cur:
            cur.execute(_MARK_FAILED_SQL, (gen_id,))
        raise

    return total


# ==============================================================================
# 校验：building → ready
# ==============================================================================

# 抽样片数。不是"随便看看"：位置字段坏掉是系统性的（序列化 bug、切分错位、
# 换了 offset 口径），5 片足够抓到；而全量扫描要把每一片的 position 都读出来，
# 对一个几千片的代次就是几百 KB 的无谓搬运。
_SAMPLE_SIZE = 5


class ValidationError(RuntimeError):
    """这一代的片段数据不合格，不能上线。

    与 GenerationStateError 的分工：
        ValidationError      数据有问题 → 人去看片段、看归属、看切分
        GenerationStateError 状态不对   → 人去看流程（谁把它改成 ready/active 了）

    混成一个的话，运维拿到报错不知道该查数据还是查时序。
    """


_SELECT_GEN_FOR_VALIDATE_SQL = """
SELECT kb_id::text, status FROM index_generations WHERE id = %s FOR UPDATE
"""

_COUNT_CHUNKS_SQL = """
SELECT count(*) FROM indexed_chunks WHERE generation_id = %s
"""

# 归属：任何一片的 version → document 不属于该代次的 kb，就算串库。
# 内连接是安全的：indexed_chunks.document_version_id 有外键，version 与 document
# 都必然存在，不存在"悬空片段"这种可能。
_COUNT_FOREIGN_CHUNKS_SQL = """
SELECT count(*)
  FROM indexed_chunks c
  JOIN document_versions v ON v.id = c.document_version_id
  JOIN documents d ON d.id = v.document_id
 WHERE c.generation_id = %s
   AND d.kb_id <> %s
"""

# 覆盖面：该 kb 下每个"未删除、且当前版本解析成功"的文档，都必须在 G2 有片段。
# 两个排除是必须的，否则每次校验都误报：
#   · deleted_at IS NOT NULL —— 已删文档按 AUTH-10 不该进新代次
#   · parse_status 不属于成功态 —— 解析就失败了，当然没有片段
_COUNT_UNCOVERED_SQL = """
SELECT count(*)
  FROM documents d
  JOIN document_versions v ON v.id = d.current_version_id
 WHERE d.kb_id = %s
   AND d.deleted_at IS NULL
   AND d.current_version_id IS NOT NULL
   AND v.parse_status = ANY(%s::text[])
   AND NOT EXISTS (
       SELECT 1 FROM indexed_chunks c
        WHERE c.generation_id = %s
          AND c.document_version_id = d.current_version_id)
"""

# 抽样只取"位置"与"长度"，不取正文：长度恒等式要在库里算，正文不必搬到应用层。
_SAMPLE_SQL = """
SELECT rn, source_position, char_length(content)
  FROM (SELECT source_position,
               content,
               row_number() OVER (ORDER BY document_version_id, chunk_no) AS rn
          FROM indexed_chunks
         WHERE generation_id = %s) t
 WHERE rn = ANY(%s::bigint[])
 ORDER BY rn
"""

_MARK_READY_SQL = """
UPDATE index_generations SET status = 'ready'
 WHERE id = %s AND status = 'building'
"""

_DELETE_CHUNKS_SQL = """
DELETE FROM indexed_chunks WHERE generation_id = %s
"""

_ABANDON_SQL = """
UPDATE index_generations SET status = 'failed'
 WHERE id = %s AND status = 'building'
"""


def validate_generation(conn, gen_id: str) -> None:
    """四项校验全过则把代次推进到 `ready`；任一不过则废掉这一代。

    为什么先写 validate 再写 activate（顺序不能反）
    ----------------------------------------------
    先切再验，线上就会先读到一份没验过的索引；验完再切，最坏情况是"白构建一次"。
    切换失败的代价是用户看到错答案，构建失败的代价只是多花几分钟。

    四项检查
    --------
    1. 片段数 > 0 —— 0 片意味着切分崩了或内容为空，上线就是永久检索不到东西
    2. 归属 —— 所有片段版本都属于本代次 kb 下的文档（防串库：把 A 库片段挂进
       B 库的代次，检索会跨区泄露）
    3. 覆盖面 —— 该 kb 下每个未删除文档的当前版本都必须在 G2 有片段
       （强口径：不只看"G1 覆盖过的"，因为"从 G1 就漏了的文档"用 G1 对账永远查不出）
    4. 抽样位置 —— 等距取 ≤5 片：`json.loads(source_position)` 是 dict、两个偏移是
       真 int、`0 <= char_start < char_end`，且 **`char_end - char_start` 必须等于
       `char_length(content)`**。切分层保证 `content = text[cs:ce]`，这条恒等式一破
       就是偏移漂移——比"JSON 解析失败"隐蔽得多，只看 `cs < ce` 抓不到

    为什么全程持 `FOR UPDATE`
    ------------------------
    与 fill_generation 锁同一行，所以"边填边验"不会发生：校验会等填充的事务结束。
    也保证"检查完"到"置 ready"之间没人能插进来改片段或改状态。

    为什么不过就清片段 + 置 failed（不是留着重试）
    --------------------------------------------
    一个代次要么是"按同一套规则建全了"，要么什么都不是。留在 building 让人反复试，
    试错成本低但状态会长期悬着；留在 failed 还占着片段，则"这代建全没有"更难查。
    代价说清楚：**废掉之后不可修复**——fill 只接受 building，唯一出路是建新代次。
    清理与置 failed 都在同一保存点里；清理自己再失败时整体回滚，代次留在 building、
    片段不丢，错误照实抛出，不假装成功。

    ⚠️ 状态要落库仍需调用方 commit（约定 B）。调用方 rollback() 会把 failed 与删除
    一起撤销，代次回到 building、片段回来。脚本写法：`try: validate(); commit() except: commit()`。

    异常
    ----
    LookupError          代次不存在
    GenerationStateError 代次不是 building（ready/active/retired/failed 都不许再验）
    ValidationError      四项检查不过（此时代次已被置 failed 且片段已清）
    """
    _check_uuid(gen_id, "generation_id")

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(_SELECT_GEN_FOR_VALIDATE_SQL, (gen_id,))
        row = cur.fetchone()

    if row is None:
        raise LookupError(f"代次不存在：{gen_id}")

    kb_id, status = row
    if status != "building":
        raise GenerationStateError(
            f"代次 {gen_id} 的 status 是 {status!r}，只有 building 才允许校验。"
            "ready/active 的代次再验一次，会让'已经过了'这件事变得不可信"
        )

    try:
        # 保存点：四项检查里若有 SQL 报错，连接会进入 aborted，之后的清理发不出去。
        # 回滚到保存点让连接立刻可用，清理才有机会执行。
        with _savepoint(conn):
            _check_chunks(conn, gen_id, kb_id)
            _mark_ready(conn, gen_id)
    except ValidationError:
        _abandon(conn, gen_id)
        raise


def _check_chunks(conn, gen_id: str, kb_id: str) -> None:
    """四项检查，不过就抛 ValidationError（报错里带上数量，能直接判断严重程度）。"""
    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(_COUNT_CHUNKS_SQL, (gen_id,))
        total = cur.fetchone()[0]
        if total == 0:
            raise ValidationError(
                f"代次 {gen_id} 一个片段都没有：切分崩了、文档全空，或者 fill 根本没跑。"
                "这种代次上线等于让检索永久返回空"
            )

        cur.execute(_COUNT_FOREIGN_CHUNKS_SQL, (gen_id, kb_id))
        foreign = cur.fetchone()[0]
        if foreign:
            raise ValidationError(
                f"代次 {gen_id} 有 {foreign} 个片段的文档不属于本知识库 {kb_id}："
                "串库会让检索跨工作区泄露，必须清掉这些片段再重填"
            )

        cur.execute(
            _COUNT_UNCOVERED_SQL,
            (kb_id, sorted(SUCCESS_PARSE_STATUSES), gen_id),
        )
        missing = cur.fetchone()[0]
        if missing:
            raise ValidationError(
                f"代次 {gen_id} 漏了 {missing} 份文档：它们未删除、当前版本解析成功，"
                "却在 G2 里没有任何片段。换规则重建时丢了一份制度，没人会发现"
            )

        indices = _sample_indices(total, _SAMPLE_SIZE)
        cur.execute(_SAMPLE_SQL, (gen_id, indices))
        rows = cur.fetchall()

    if len(rows) != len(indices):
        raise ValidationError(
            f"抽样期间片段数变了：想抽 {len(indices)} 片，只取到 {len(rows)} 片。"
            "有别的连接在改这一代，校验结果不可信"
        )

    _check_positions(rows)


def _check_positions(rows) -> None:
    """抽样片的位置字段：能解析、是真 int、区间非空、长度与 content 相等。"""
    for rn, raw, clen in rows:
        try:
            pos = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ValidationError(
                f"第 {rn} 片的 source_position 不是合法 JSON：{str(raw)[:60]!r}"
            ) from exc

        if not isinstance(pos, dict):
            raise ValidationError(
                f"第 {rn} 片的 source_position 应为 JSON 对象，实际是 {type(pos).__name__}"
            )

        cs = pos.get("char_start")
        ce = pos.get("char_end")
        for name, value in (("char_start", cs), ("char_end", ce)):
            # bool 必须单独拦：isinstance(True, int) 为真，JSON 里写 true 会溜过去
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValidationError(
                    f"第 {rn} 片的 {name} 不是整数：{value!r}。"
                    '正确形态 {"char_start": 120, "char_end": 380, "section": "3.2"}'
                )

        if cs < 0 or ce <= cs:
            raise ValidationError(
                f"第 {rn} 片的区间非法：[{cs}, {ce})。引用会指到文本之外或指向空区间"
            )

        if ce - cs != clen:
            raise ValidationError(
                f"第 {rn} 片的区间长度 {ce - cs} 与 content 长度 {clen} 不一致："
                "切分层保证 content = text[char_start:char_end]，"
                "两者不等说明偏移已经和原文错位，引用会指错行且不报错"
            )


def _sample_indices(total: int, size: int) -> list[int]:
    """在 1..total 的名次上等距取 min(size, total) 个。

    为什么等距而不是 random.sample：同一代次每次抽到同一批，测试不会偶发红；
    而位置字段坏掉是系统性的（代码 bug），等距照样抓得到。真随机只会把
    "上次过这次不过"变成排查负担。
    """
    k = min(size, total)
    if k <= 1:
        return [1]
    # total >= k 时步长 (total-1)/(k-1) >= 1，所以名次严格递增、不会重号
    return [1 + (i * (total - 1)) // (k - 1) for i in range(k)]


def _mark_ready(conn, gen_id: str) -> None:
    """条件 UPDATE 推进状态；rowcount 不是 1 说明锁没起作用，必须炸。"""
    with conn.cursor() as cur:
        cur.execute(_MARK_READY_SQL, (gen_id,))
        if cur.rowcount != 1:
            raise RuntimeError(
                f"代次 {gen_id} 置 ready 时状态已不是 building（rowcount={cur.rowcount}）。"
                "本函数持有该行的 FOR UPDATE 锁，出现这种情况说明锁没有生效"
            )


def _abandon(conn, gen_id: str) -> None:
    """废掉不合格的代次：清片段 + 置 failed，两步同一保存点。

    清理自己失败时整体回滚 → 代次留在 building、片段还在，错误照实抛出。
    宁可留着现场让人查，也不要"片段删了一半、状态还是 building"这种半成品。
    """
    with _savepoint(conn):
        with conn.cursor() as cur:
            cur.execute(_DELETE_CHUNKS_SQL, (gen_id,))
            cur.execute(_ABANDON_SQL, (gen_id,))


# ==============================================================================
# 切换：一条共用路径，两个入口（激活 / 回滚）
# ==============================================================================

# 锁 kb 行。两个并发切换必须串行，否则两边都读到同一个旧指针，
# 各自退休、各自激活，最后指针指向谁由提交顺序决定。
# deleted_at 一起读回来，省一次往返：给已删知识库切索引没有意义。
_SELECT_KB_FOR_SWITCH_SQL = """
SELECT active_generation_id::text, (deleted_at IS NOT NULL)
  FROM knowledge_bases
 WHERE id = %s
   FOR UPDATE
"""

_SELECT_GEN_FOR_SWITCH_SQL = """
SELECT kb_id::text, status FROM index_generations WHERE id = %s FOR UPDATE
"""

# 按「kb + 状态」退休，不按指针。指针漂了（指向 A，B 也是 active）时，
# 按指针只会退休 A，B 永远留在 active；按 kb 扫一遍能把这类脏状态一次收干净。
_RETIRE_ACTIVE_SQL = """
UPDATE index_generations SET status = 'retired'
 WHERE kb_id = %s AND status = 'active' AND id <> %s
"""

# 目标状态由参数给：激活是 ready→active，回滚是 retired→active。
# 写死成 'ready' 的话，回滚这条边会被自己挡掉。
_SET_ACTIVE_SQL = """
UPDATE index_generations SET status = 'active'
 WHERE id = %s AND status = %s
"""

# 回滚前的空代次守卫。只数行，不拉正文。
_COUNT_GEN_CHUNKS_SQL = """
SELECT count(*) FROM indexed_chunks WHERE generation_id = %s
"""

_SET_POINTER_SQL = """
UPDATE knowledge_bases SET active_generation_id = %s WHERE id = %s
"""


def _switch_to(
    conn,
    kb_id: str,
    gen_id: str,
    *,
    from_status: str,
    action: str,
    hint: str,
    require_chunks: bool = False,
) -> None:
    """把某一代切上线：旧 active 退休、目标 → active、指针改过去。

    激活与回滚只差两处：目标必须是什么状态（ready / retired），以及要不要
    重查片段数。其余四步（锁序、退休扫描、rowcount 自证、指针最后改）必须
    完全一致——两条边各写一份，将来修「孤儿 active」这类问题时就会只修一边。

    参数
    ----
    from_status     目标当前必须是什么状态，别的状态一律拒
    action          "激活" / "回滚"，只用于报错文案，不参与判断
    hint            报错时的补充说明（两种操作的补救办法不同）
    require_chunks  True 时先查目标代次还有没有片段

    为什么激活不查片段数、回滚要查
    ----------------------------
    激活紧跟在 validate_generation 后面，那一轮已在一把行锁里证明过 count>0，
    再查一次是把同一个事实验两遍。retired 代次是**很久以前**的结论，中间可能
    被 delete_document_chunks 删空——那时切过去，整个知识库会静默变成搜不到
    任何东西，且没有任何报错。两种输入的可信度不同，检查就不能对称。

    三步顺序与锁序
    --------------
    先锁 kb 行、再锁代次行（固定顺序，避免与另一条切换路径交叉成死锁），然后：
        ① 该 kb 所有 active（除目标）→ retired
        ② 目标 from_status → active，rowcount 必须 1
        ③ knowledge_bases.active_generation_id = 目标，rowcount 必须 1
    三步在同一事务里，任一步抛都整体作废（提交权在调用方，约定 B）。
    指针放最后改：它是"线上读哪一代"的唯一开关，只在前面都成了之后才动。

    为什么不用一条 CTE 写完
    ----------------------
    `WITH ... UPDATE ... RETURNING` 能一把改完，但拿不到"是哪一步没成"。三次
    条件 UPDATE 各自的 rowcount 让报错能说清是"旧代次不是 active"还是"目标不是
    from_status"。切换是低频手工操作，两次多余的往返换可读的报错，划算。

    为什么服务层校验（而不是数据库外键）
    -----------------------------------
    契约 B5 + 议题四已决议：给 active_generation_id 加复合外键要先给
    index_generations 加 UNIQUE (id, kb_id)，属 TDD 范围。今天"指针指向别的 kb
    的代次"只能在这里拦——所以第 2 步的 kb_id 比对不是可选的礼貌检查。

    异常
    ----
    LookupError          知识库或代次不存在
    GenerationStateError 知识库已删除 / 代次不属于该 kb / 代次状态不是 from_status
                         / require_chunks 且目标一片都没有
    """
    _check_uuid(kb_id, "kb_id")
    _check_uuid(gen_id, "generation_id")

    with conn.cursor(row_factory=tuple_row) as cur:
        cur.execute(_SELECT_KB_FOR_SWITCH_SQL, (kb_id,))
        kb_row = cur.fetchone()
        if kb_row is None:
            raise LookupError(f"知识库不存在：{kb_id}")
        if kb_row[1]:
            raise GenerationStateError(
                f"知识库 {kb_id} 已逻辑删除，不再{action}索引代次"
            )

        cur.execute(_SELECT_GEN_FOR_SWITCH_SQL, (gen_id,))
        gen_row = cur.fetchone()
        if gen_row is None:
            raise LookupError(f"代次不存在：{gen_id}")

        gen_kb_id, gen_status = gen_row
        if gen_kb_id != kb_id:
            raise GenerationStateError(
                f"代次 {gen_id} 属于知识库 {gen_kb_id}，不能切到 {kb_id} 上。"
                "表上没有外键（契约 B5），这一层拦不住就是跨库串数据"
            )
        if gen_status != from_status:
            raise GenerationStateError(
                f"代次 {gen_id} 的 status 是 {gen_status!r}，"
                f"只有 {from_status} 才能{action}。{hint}"
            )

        if require_chunks:
            cur.execute(_COUNT_GEN_CHUNKS_SQL, (gen_id,))
            if cur.fetchone()[0] == 0:
                raise GenerationStateError(
                    f"代次 {gen_id} 一个片段都没有，不能{action}到它。"
                    "切过去之后整个知识库会静默变成搜不到任何东西——"
                    "没有任何报错，只是所有提问都答不出"
                )

        cur.execute(_RETIRE_ACTIVE_SQL, (kb_id, gen_id))

        cur.execute(_SET_ACTIVE_SQL, (gen_id, from_status))
        if cur.rowcount != 1:
            raise RuntimeError(
                f"代次 {gen_id} 置 active 失败（rowcount={cur.rowcount}）："
                "持有 FOR UPDATE 锁却改不到行，说明锁没有生效"
            )

        cur.execute(_SET_POINTER_SQL, (gen_id, kb_id))
        if cur.rowcount != 1:
            raise RuntimeError(
                f"知识库 {kb_id} 的指针更新失败（rowcount={cur.rowcount}）："
                "上一条语句刚锁过这一行，正常不可能发生"
            )


def activate_generation(conn, kb_id: str, gen_id: str) -> None:
    """把校验过的某一代切上线：ready → active，旧 active → retired。

    只认 ready：这是"必须先过 validate_generation"的物理实现。放宽到 building，
    没校验过的代次就能上线，用户会看到漏了文档的答案。

    不做空片段检查——validate 刚在同一把行锁里证明过 count>0（见 _switch_to）。

    异常见 _switch_to：LookupError / GenerationStateError。
    """
    _switch_to(
        conn,
        kb_id,
        gen_id,
        from_status="ready",
        action="激活",
        hint="先跑 validate_generation：没过校验的代次上线，用户会看到漏了文档的答案",
    )


def rollback_generation(conn, kb_id: str, target_gen_id: str) -> None:
    """把指针切回一个**曾经上线、被换下来**的代次：retired → active。

    这是五态状态机的最后一条边，也是五条边里唯一"往回走"的。它不是撤销事务：
    G1 的片段一直在库里躺着，这个函数只改三处——旧 active 退休、目标
    retired→active、指针改回去。

    对称性
    ------
    再回滚一次就切回来：G1 active → 回滚到 G2 → 再回滚到 G1。所以它实质上是
    "切到一个 retired 代次"，名字只为对齐 09 文档的 T3-15，不代表有方向。

    只认 retired
    -----------
    ready 不给过：那等于开一条绕过 activate 语义的路（未激活的代次直接变
    active）。想让新代次上线，走 activate_generation。
    failed 更不给过：那一代要么构建中断、要么校验不过，片段已被清空。
    当前 active 自己也不给过（它的状态是 active，不是 retired）——"重复回滚"
    因此自然被拒，不需要额外的判断。

    回滚 ≠ 恢复内容
    --------------
    切回去读到的是**建 G1 时的片段**（v1 的口径），不是把 v2 的内容倒退回去。
    G1 建好之后新增的文档在 G1 里没有片段，回滚后它们搜不到——这是
    document_versions 没有正文列（B4）导致的限制，02 文档 L15 写明。

    AUTH-11 的边界
    --------------
    本函数不判权限，也不恢复任何被删除的数据：已删文档的片段由
    delete_document_chunks 在**所有代次**里删掉，所以回滚不会把它复活。
    "旧代次读受限文档仍被拒"要靠检索层每次重判，不由这里保证。

    异常见 _switch_to：LookupError / GenerationStateError（含"目标一片都没有"）。
    """
    _switch_to(
        conn,
        kb_id,
        target_gen_id,
        from_status="retired",
        action="回滚",
        hint=(
            "回滚只能切回曾经上线、被换下来的代次（status='retired'）；"
            "新代次想上线请走 activate_generation"
        ),
        require_chunks=True,
    )


# ==============================================================================
# 小工具
# ==============================================================================


@contextmanager
def _savepoint(conn):
    """在**已有事务**里开 SAVEPOINT：正常退出 RELEASE，出错回滚到它。

    为什么不直接 `with conn.transaction()`：psycopg 的 Connection.transaction()
    行为取决于"进来时有没有事务"——

        · 已在 INTRANS 里 → 只建 SAVEPOINT，退出时 RELEASE，**不提交**  ← 我们要的
        · 否则            → 自己 BEGIN，退出时 **COMMIT**          ← 会把 2A 的活一起提交

    后者是违约（提交权归调用方）。fill_generation 开头那条
    `SELECT ... FOR UPDATE` 已经保证了 INTRANS，这里的断言防的是
    "以后有人把这个 with 挪到 SELECT 之前"。
    """
    if conn.info.transaction_status != TransactionStatus.INTRANS:
        raise RuntimeError(
            "SAVEPOINT 必须开在已有事务里；此刻连接不在事务中，"
            "with conn.transaction() 会自行 BEGIN 并在退出时提交外层的活"
        )
    with conn.transaction():
        yield


def _unpack_item(item) -> tuple[str, str]:
    """把 items 的一项拆成 (version_id, text)，形状不对就给一句人话。"""
    try:
        version_id, text = item
    except (TypeError, ValueError) as exc:
        raise TypeError(
            f"items 的每一项必须是 (document_version_id, parsed_text) 二元组，"
            f"收到 {item!r}"
        ) from exc
    return version_id, text


def _check_uuid(value, name: str) -> str:
    """本地校验 ID 格式，报错能指明是哪个参数。

    与 indexing._check_uuid 同款，但不跨模块 import 那个私有名：
    私有名字一旦被别的模块引用，就不再是"内部实现"，改它要改两个地方。
    这几行重复比那个耦合划算。
    """
    if not isinstance(value, str):
        raise TypeError(f"{name} 必须是 str，收到 {type(value).__name__}")
    try:
        uuid.UUID(value)
    except (ValueError, AttributeError, TypeError) as exc:
        raise ValueError(f"{name} 不是合法 UUID：{value!r}") from exc
    return value


def _check_fingerprint(value) -> str:
    """指纹必须是 config_fingerprint() 产出的 16 位小写 hex。

    校验而不是照收：列是 TEXT，写进 "cfg-g1" 这种手写标签也能存下，
    之后"指纹变了没"就永远比不出来。
    """
    if not isinstance(value, str):
        raise TypeError(f"fingerprint 必须是 str，收到 {type(value).__name__}")
    fp = value.strip().lower()
    if len(fp) != 16 or not set(fp) <= _FP_ALPHABET:
        raise ValueError(
            f"fingerprint 必须是 config_fingerprint() 产出的 16 位 hex，收到 {value!r}"
        )
    return fp
