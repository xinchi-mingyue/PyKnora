"""引用接口（契约 D1 第 9 条，成员四 + 成员二）。

契约 C1 的目录清单里没有列出本文件，但 D1 第 9 条要求 GET /citations/{cid}，
且 AUTH-08/09/10 都依赖它，所以单独成文件。
"""

from fastapi import APIRouter

router = APIRouter(prefix="/citations", tags=["citations"])

# TODO(成员四)：GET /citations/{cid}   打开引用（二次鉴权）   成员且有该引用读权
#
#   返回（契约 D3）：chunk_id、document_id、content、source_position、document_name
#
# TODO(成员二)：原文真正的读取（按 document_version_id + source_position 取回）在本模块落地；
#   成员四负责"取之前先 require 一次"，按议题一默认选项 C（两处都判）。
#
# 关键约束：
#   - 不能因为回答里有 chunk_id 就放行（讲义 7.4）。
#   - 文档已逻辑删除、或成员已被撤权时，旧链接必须拒绝（AUTH-09 / AUTH-10）。
