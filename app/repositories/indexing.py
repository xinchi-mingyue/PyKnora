"""索引代次与片段的数据访问（成员三）。

检索侧的读取（成员四）也走这里，避免两处各写一份 SQL。

本文件目前落地的是被 2A 与检索依赖的函数：
  - B4 删除清理钩子、引用原文读取（成员二）
  - 检索范围与关键词检索（成员四）
其余索引构建/切换仍留给成员三。
"""

import os
import re
from collections.abc import Sequence
from typing import Any

from psycopg import Connection
from psycopg.rows import dict_row

from app.models.entities import IndexedChunk

# TODO(成员三)：
#   create_generation(conn, kb_id, generation_no, config_fingerprint, status) -> IndexGeneration
#   next_generation_no(conn, kb_id) -> int
#   set_generation_status(conn, generation_id, status) -> None
#   set_active_generation(conn, kb_id, generation_id) -> None      事务内原子更新
#   get_active_generation(conn, kb_id) -> IndexGeneration | None
#   insert_chunks(conn, generation_id, version_id, chunks) -> int


# ---------------------------------------------------------------- 成员二（写入 / 删除侧）


def delete_chunks_by_document(conn: Connection, document_id: str) -> int:
    """契约 B4 第 ② 步：按文档清片段，返回删除行数。

    由 2A 的删除流程调用；只按 document_version 归属删，不碰别的文档。
    """
    cur = conn.execute(
        """
        DELETE FROM indexed_chunks
         WHERE document_version_id IN (
               SELECT id FROM document_versions WHERE document_id = %s::uuid
         )
        """,
        (document_id,),
    )
    return cur.rowcount


def get_chunk_context(conn: Connection, chunk_id: str) -> dict | None:
    """按 cid（= indexed_chunks.id，契约议题五）取原文与归属信息。

    返回的 workspace_id / deleted_at 供 2A 做二次鉴权和“已删拒绝”判断，
    不带标题以外的任何展示字段，拒绝时不会泄露正文。
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT c.id::text            AS chunk_id,
                   c.content,
                   c.source_position,
                   v.id::text            AS version_id,
                   v.document_id::text   AS document_id,
                   d.logical_name        AS document_name,
                   d.workspace_id::text  AS workspace_id,
                   d.deleted_at
              FROM indexed_chunks c
              JOIN document_versions v ON v.id = c.document_version_id
              JOIN documents d         ON d.id = v.document_id
             WHERE c.id = %s::uuid
            """,
            (chunk_id,),
        )
        return cur.fetchone()


# ---------------------------------------------------------------- 成员四（检索读取）
# 这些是检索侧的只读 SQL，不做权限判断——权限由调用方先 require() 完成。
# 约定：UUID 列一律 `::text` 读出/比较，Python 层全程用字符串，
#       避免 psycopg 把 uuid 对象和 text 参数混用导致 "operator does not exist: text = uuid"。


def get_current_version_id(conn: Connection, document_id: str) -> str | None:
    """文档当前活动版本 id；文档不存在返回 None。

    引用复核用它判断「引用的还是不是当前版本」：切换版本后旧引用必须失效
    （讲义 6.5 / 硬门槛 3）。
    """
    sql = """
        SELECT current_version_id::text
        FROM documents
        WHERE id::text = %s
    """
    with conn.cursor() as cur:
        cur.execute(sql, (document_id,))
        row = cur.fetchone()
    return row[0] if row else None


def get_searchable_scope(conn: Connection, kb_id: str) -> dict | None:
    """取知识库的可检索范围：真实 workspace_id、active 代次、是否已删除。"""
    sql = """
        SELECT workspace_id::text, active_generation_id::text, deleted_at
        FROM knowledge_bases
        WHERE id::text = %s
    """
    with conn.cursor() as cur:
        cur.execute(sql, (kb_id,))
        row = cur.fetchone()
    if row is None:
        return None
    return {
        "workspace_id": row[0],
        "active_generation_id": row[1],
        "kb_deleted_at": row[2],
    }


def list_searchable_documents(
    conn: Connection, kb_id: str
) -> list[tuple[str, str, str]]:
    """取该库下未删除、且已有当前版本的文档 (document_id, current_version_id, logical_name)。"""
    sql = """
        SELECT id::text, current_version_id::text, logical_name
        FROM documents
        WHERE kb_id::text = %s
          AND deleted_at IS NULL
          AND current_version_id IS NOT NULL
    """
    with conn.cursor() as cur:
        cur.execute(sql, (kb_id,))
        return cur.fetchall()


_SEARCH_MODES = ("keyword", "keyword_terms", "trgm", "fusion")

# keyword：整句子串匹配，按 chunk_no 排序——与 Day02 行为逐字一致。
# 注意这是"可用性基线"，不是"相关性排序"：自然语言问句几乎不会原样出现在正文里。
_KEYWORD_SEARCH_SQL = """
    SELECT id::text, generation_id::text, document_version_id::text,
           chunk_no, content, source_position
    FROM indexed_chunks
    WHERE generation_id::text = %(generation_id)s
      AND document_version_id::text = ANY(%(version_ids)s)
      AND content ILIKE %(pattern)s
    ORDER BY chunk_no
    LIMIT %(top_k)s
"""

# keyword_terms：关键词 OR 召回，按「命中词数 / 词数」排序——只用 ILIKE，
# 不调用 similarity()，所以不依赖 pg_trgm。keyword 整句匹配对自然语言问句
# 几乎必空（45 题 0 命中），这个模式给出"纯关键词路线"自己的可用数值。
# score 与 fusion 的第一项同口径（都在 [0,1]），但不掺整句相似度。
_KEYWORD_TERMS_SEARCH_SQL = """
    SELECT id, generation_id, document_version_id, chunk_no, content,
           source_position, score
    FROM (
        SELECT c.id::text AS id,
               c.generation_id::text AS generation_id,
               c.document_version_id::text AS document_version_id,
               c.chunk_no, c.content, c.source_position,
               (SELECT count(*)
                  FROM unnest(%(patterns)s::text[]) AS p
                 WHERE c.content ILIKE p)::float8
               / %(term_count)s::float8 AS score
          FROM indexed_chunks c
         WHERE c.generation_id::text = %(generation_id)s
           AND c.document_version_id::text = ANY(%(version_ids)s)
           AND c.content ILIKE ANY(%(patterns)s::text[])
    ) AS scored
    WHERE score >= %(min_score)s
    ORDER BY score DESC, chunk_no, id
    LIMIT %(top_k)s
"""

# trgm：pg_trgm 三元组相似度。内层先算分，外层再过滤排序，
# 避免 similarity() 在 SELECT 与 WHERE 里各算一次导致的口径歧义。
# 排序带 chunk_no / id 兜底：分数相同的行若顺序不定，测试会时绿时红。
# 没有用 `content % %(query)s`：该操作符依赖连接级 GUC，set_limit() 会污染同连接的其他查询。
_TRGM_SEARCH_SQL = """
    SELECT id, generation_id, document_version_id, chunk_no, content,
           source_position, score
    FROM (
        SELECT id::text AS id,
               generation_id::text AS generation_id,
               document_version_id::text AS document_version_id,
               chunk_no, content, source_position,
               similarity(content, %(query)s) AS score
        FROM indexed_chunks
        WHERE generation_id::text = %(generation_id)s
          AND document_version_id::text = ANY(%(version_ids)s)
    ) AS scored
    WHERE score >= %(min_score)s
    ORDER BY score DESC, chunk_no, id
    LIMIT %(top_k)s
"""

# ---------------------------------------------------------------- fusion（M3-4）
# 病根：similarity 是 Jaccard，分母含片段侧全部 trigram——正文越长分数越低，
#       整句问句对 350 字正文只剩 0.003–0.05（docs/Day03/01-优化选型.md §3.5）。
# 治法：只在「问句侧」提信息量——取 2–4 字子串，用文档频率 df 筛掉泛词
#       （"公司""员工""是多少"），剩下的低 df 词命中即召回，再与 similarity 加权融合。
#       df 的分母固定，不受片段长度影响，正好绕开 Jaccard 的结构性稀释。
FUSION_TOP_TERMS = 5  # 保留前 K 个低 df 词
FUSION_MAX_DF_RATIO = 0.20  # df 超过总片段数 20% 视为泛词丢弃
FUSION_W1 = 0.6  # 词命中率权重
FUSION_W2 = 0.4  # 整句相似度权重

# 标点/空白处断开，避免"注册资本是多少"跨标点拼出伪词
_TERM_SPLIT_RE = re.compile(r"[^\u4e00-\u9fffA-Za-z0-9]+")

# 一次查询算出所有候选词的 df 与总片段数：df 是库的属性，不能靠 Python 侧猜
_FUSION_DF_SQL = """
    WITH scope AS (
        SELECT content
          FROM indexed_chunks
         WHERE generation_id::text = %(generation_id)s
           AND document_version_id::text = ANY(%(version_ids)s)
    )
    SELECT t.term,
           count(*) FILTER (WHERE s.content ILIKE ('%%' || t.term || '%%')) AS df,
           (SELECT count(*) FROM scope) AS total
      FROM (SELECT unnest(%(terms)s::text[]) AS term) AS t
     CROSS JOIN scope AS s
     GROUP BY t.term
"""

# df 抽词的快路径：语义与原 SQL 完全等价，只换谓词。
#
# 病根：`ILIKE ('%' || term || '%')` 的 pattern 是运行时拼接，CROSS JOIN 出来的
#   每一行（候选词数 × 片段数，中位 2244、最长 6052）都是一个新 pattern，
#   PostgreSQL 每次都要重新解析通配符、做大小写折叠；而 FILTER 对全部行求值，
#   不会因为多数候选词 df=0 就提前退出。
# 治法：lower(content) 在 CTE 里对每个片段只算一次（6052 次 → 68 次），
#   比较改用 strpos（纯子串搜索，无 pattern 解析）。中文语料上
#   `strpos(lower(a), lower(b)) > 0` 与 `a ILIKE '%'||b||'%'` 等价。
# 实测（35 题 × 5 轮，见 docs/Day04/06-优化选型与前后对比.md §2.3.4）：
#   P50 8.91 → 2.68 ms（−70%），逐样本配对差 175/175 全为正。
#
# 为什么 term 保留原始大小写：下游 _fusion_terms 用 order={term: index} 把结果
#   映回原候选列表，返回小写 term 会直接 KeyError。lower 只在谓词里对 term 求值。
_FUSION_DF_SQL_FAST = """
    WITH scope AS (
        SELECT lower(content) AS lc
          FROM indexed_chunks
         WHERE generation_id::text = %(generation_id)s
           AND document_version_id::text = ANY(%(version_ids)s)
    ),
    tot AS (SELECT count(*) AS n FROM scope)
    SELECT t.term,
           count(*) FILTER (WHERE strpos(s.lc, lower(t.term)) > 0) AS df,
           (SELECT n FROM tot) AS total
      FROM (SELECT unnest(%(terms)s::text[]) AS term) AS t
     CROSS JOIN scope AS s
     GROUP BY t.term
"""

# 开关（契约 E5 要求评审现场能切）：0 = 回退原 ILIKE 实现，其余 = 快路径。
# 模块级读取 —— 改环境变量后必须重启进程才生效，见 06 §3.2。
FUSION_DF_FASTPATH = os.getenv("FUSION_DF_FASTPATH", "1") != "0"


def _fusion_df_sql() -> str:
    """按开关返回 df 抽词 SQL。做成函数而不是在调用处写三元式，便于测试替换开关。"""
    return _FUSION_DF_SQL_FAST if FUSION_DF_FASTPATH else _FUSION_DF_SQL


# 召回用 ILIKE ANY（命中任一词即可），排序用融合分：
#   score = w1 × (命中词数 / 词数) + w2 × similarity(整句)
# 第一项是"问句里的信息有多少落在片段里"，分子分母都只看问句，不吃片段长度。
_FUSION_SEARCH_SQL = """
    SELECT id, generation_id, document_version_id, chunk_no, content,
           source_position, score
    FROM (
        SELECT c.id::text AS id,
               c.generation_id::text AS generation_id,
               c.document_version_id::text AS document_version_id,
               c.chunk_no, c.content, c.source_position,
               %(w1)s * (
                   (SELECT count(*)
                      FROM unnest(%(patterns)s::text[]) AS p
                     WHERE c.content ILIKE p)::float8
                   / %(term_count)s::float8
               )
               + %(w2)s * similarity(c.content, %(query)s) AS score
          FROM indexed_chunks c
         WHERE c.generation_id::text = %(generation_id)s
           AND c.document_version_id::text = ANY(%(version_ids)s)
           AND c.content ILIKE ANY(%(patterns)s::text[])
    ) AS scored
    WHERE score >= %(min_score)s
    ORDER BY score DESC, chunk_no, id
    LIMIT %(top_k)s
"""


def _candidate_terms(query: str, min_len: int = 2, max_len: int = 4) -> list[str]:
    """按连续片段生成 2–4 字候选子串，按出现顺序去重。

    不做词典分词：项目没有中文分词依赖，而 df 过滤能自动淘汰"的注""册资"
    这类跨词边界的伪词（它们在原文里 df=0），等价于一个零成本分词器。
    """
    terms: list[str] = []
    seen: set[str] = set()
    for segment in _TERM_SPLIT_RE.split(query):
        if not segment:
            continue
        length = len(segment)
        for size in range(min_len, min(max_len, length) + 1):
            for start in range(length - size + 1):
                term = segment[start : start + size]
                if term not in seen:
                    seen.add(term)
                    terms.append(term)
    return terms


def _pick_terms(scored: list[tuple[str, int]], top_terms: int) -> list[str]:
    """按 df 升序挑词；互为子串的候选只留排在前面的那个。

    "注册资本"(df=2) 与"注册"/"资本"/"册资"并存时只留前者：命中父串必然命中子串，
    父串信息量更高，同时留着只会让"命中词数/词数"这个分母虚高。
    """
    picked: list[str] = []
    for term, _df in scored:
        if any(term in kept or kept in term for kept in picked):
            continue
        picked.append(term)
        if len(picked) >= top_terms:
            break
    return picked


def _fusion_terms(
    conn: Connection,
    generation_id: str,
    version_ids: Sequence[str],
    query: str,
    top_terms: int,
    max_df_ratio: float,
) -> list[str]:
    """抽词：候选子串 → 真实 df → 去掉 df=0（原文没有）和 df 过高的泛词 → 取前 K 个。

    返回空列表代表抽词失败，调用方应退化为纯 trgm。
    """
    candidates = _candidate_terms(query)
    if not candidates:
        return []
    with conn.cursor() as cur:
        cur.execute(
            _fusion_df_sql(),
            {
                "generation_id": generation_id,
                "version_ids": [str(v) for v in version_ids],
                "terms": candidates,
            },
        )
        rows = cur.fetchall()
    if not rows:
        return []
    total = rows[0][2]
    # 上限至少为 1：小库或窄范围下 total×0.2 会等于 0，把唯一命中的词也一起杀掉
    df_cap = max(1, int(total * max_df_ratio))
    scored = [(term, df) for term, df, _ in rows if 0 < df <= df_cap]
    order = {term: index for index, term in enumerate(candidates)}
    scored.sort(key=lambda item: (item[1], -len(item[0]), order[item[0]]))
    return _pick_terms(scored, top_terms)


def search_chunks(
    conn: Connection,
    generation_id: str,
    document_version_ids: Sequence[str],
    query: str,
    top_k: int,
    mode: str = "keyword",
    min_score: float = 0.0,
    fusion_top_terms: int = FUSION_TOP_TERMS,
    fusion_w1: float = FUSION_W1,
    fusion_w2: float = FUSION_W2,
) -> list[IndexedChunk]:
    """在指定代次 + 授权文档当前版本范围内检索（今天不接向量检索）。

    参数
        mode: "keyword"（默认）整句子串 ILIKE + 按 chunk_no 排序，与 Day02 完全一致；
              "keyword_terms" 用同一套抽词做 OR 召回，按命中词数/词数排序，
                            不依赖 pg_trgm；抽词失败时退化为整句 ILIKE；
              "trgm" 按 pg_trgm 相似度降序，并返回真实分数；
              "fusion" 先抽低 df 关键词召回，再按 w1×词命中率 + w2×整句相似度排序。
        min_score: 对 trgm / fusion 生效的分数下限。默认 0.0 等于不过滤
                   （两种分数都落在 [0,1]，不会为负）。
        fusion_top_terms / fusion_w1 / fusion_w2: fusion 的可调参数，默认值即
                   docs/Day03/01-优化选型.md §7.1 给出的起步值；HTTP 层不暴露，
                   只供离线 A/B 调参使用。

    为什么 trgm 不用 `content % query`：
        该操作符依赖连接级 GUC `pg_trgm.similarity_threshold`，
        `set_limit()` 改的是整条连接，连接被复用时会影响别的查询；
        显式写 `similarity(...) >= %(min_score)s` 无副作用、可测试、可复现。
        代价是放弃 GIN 索引加速——当前 240 行规模下索引本就选不上。

    为什么 fusion 抽词失败要退化为 trgm：
        "全是虚词/标点"或"候选词在语料里一个都没有"时，融合分无从算起。
        退化保证 fusion 在坏输入下不劣于 trgm，也不会返回空列表。

    为什么不做向量检索：
        仓库没有 embedding 基础设施，Day03 明确不接（见 docs/Day03/00-开工约定.md）。
    """
    if not document_version_ids:
        return []
    if mode not in _SEARCH_MODES:
        raise ValueError(
            f"未知检索模式：{mode!r}，只支持 keyword / keyword_terms / trgm / fusion"
        )

    params: dict[str, Any] = {
        "generation_id": generation_id,
        "version_ids": [str(v) for v in document_version_ids],
        "top_k": top_k,
    }
    if mode == "trgm":
        sql = _TRGM_SEARCH_SQL
        params["query"] = query
        params["min_score"] = min_score
    elif mode == "keyword_terms":
        terms = _fusion_terms(
            conn,
            generation_id,
            document_version_ids,
            query,
            fusion_top_terms,
            FUSION_MAX_DF_RATIO,
        )
        if terms:
            sql = _KEYWORD_TERMS_SEARCH_SQL
            params["patterns"] = [f"%{term}%" for term in terms]
            params["term_count"] = len(terms)
            params["min_score"] = min_score
        else:  # 抽词失败 → 退化为整句 ILIKE，绝不调用 similarity()
            sql = _KEYWORD_SEARCH_SQL
            params["pattern"] = f"%{query}%"
    elif mode == "fusion":
        terms = _fusion_terms(
            conn,
            generation_id,
            document_version_ids,
            query,
            fusion_top_terms,
            FUSION_MAX_DF_RATIO,
        )
        if terms:
            sql = _FUSION_SEARCH_SQL
            params["query"] = query
            params["patterns"] = [f"%{term}%" for term in terms]
            params["term_count"] = len(terms)
            params["w1"] = fusion_w1
            params["w2"] = fusion_w2
            params["min_score"] = min_score
        else:  # 抽词失败 → 退化为纯 trgm，不返回空
            sql = _TRGM_SEARCH_SQL
            params["query"] = query
            params["min_score"] = min_score
    else:
        sql = _KEYWORD_SEARCH_SQL
        params["pattern"] = f"%{query}%"

    with conn.cursor() as cur:
        cur.execute(sql, params)
        rows = cur.fetchall()
    # keyword 分支（及 keyword_terms 的退化路径）只 SELECT 6 列，
    # score 走 dataclass 默认值 None。
    return [IndexedChunk(*row) for row in rows]


def get_citation(conn: Connection, chunk_id: str) -> dict | None:
    """引用二次鉴权：按 cid 连表取回片段 + 文档归属 + 工作区 + 删除标记。

    与 `get_chunk_context` 等价（后者是 2A 服务层在用的版本）；
    保留本函数供检索侧直接调用，两处 SQL 口径保持一致。
    """
    sql = """
        SELECT
            ic.id::text          AS chunk_id,
            ic.content           AS content,
            ic.source_position   AS source_position,
            dv.document_id::text AS document_id,
            d.logical_name       AS document_name,
            d.workspace_id::text AS workspace_id,
            d.deleted_at         AS document_deleted_at
        FROM indexed_chunks ic
        JOIN document_versions dv ON dv.id = ic.document_version_id
        JOIN documents d          ON d.id  = dv.document_id
        WHERE ic.id::text = %s
    """
    with conn.cursor() as cur:
        cur.execute(sql, (chunk_id,))
        row = cur.fetchone()
    if row is None:
        return None
    keys = (
        "chunk_id",
        "content",
        "source_position",
        "document_id",
        "document_name",
        "workspace_id",
        "document_deleted_at",
    )
    return dict(zip(keys, row))


def list_generations(conn, kb_id: str) -> list[dict]:
    """列出某知识库的全部代次，按 generation_no 升序。"""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT id::text AS id, generation_no, status
              FROM index_generations
             WHERE kb_id = %s::uuid
             ORDER BY generation_no
            """,
            (kb_id,),
        )
        return cur.fetchall()
