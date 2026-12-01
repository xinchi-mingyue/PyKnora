"""检索接口（契约 D1 第 8 条，成员四）。"""

from fastapi import APIRouter

router = APIRouter(
    prefix="/workspaces/{wid}/knowledge-bases/{kid}/search",
    tags=["search"],
)

# TODO(成员四)：POST /workspaces/{wid}/knowledge-bases/{kid}/search   授权检索   成员
#
#   请求（契约 D3）：query、可选 top_k
#   返回（契约 D3）：items[]，每项 chunk_id、document_id、document_name、snippet、source_position
#
#   安全顺序（讲义 7.4）：
#     可信身份 → 确定获授权的知识库集合 → 限定候选范围检索
#              → 二次确认结果权限/当前状态 → 生成可引用证据
#   AUTH-07 专测：A 成员检索 B 的片段必须无命中，且响应与模型上下文都不含正文。
