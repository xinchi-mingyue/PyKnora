"""知识库接口（契约 D1 第 1～4 条，成员二）。

骨架阶段只声明 router，不写实现——留给成员二在波次 1 补齐。
"""

from fastapi import APIRouter

router = APIRouter(prefix="/workspaces/{wid}/knowledge-bases", tags=["knowledge-bases"])

# TODO(成员二)：以下 4 条路径，路径、动词、参数名不得改动（契约 D4）。
#
#   POST   /workspaces/{wid}/knowledge-bases            创建知识库     admin / contributor
#   GET    /workspaces/{wid}/knowledge-bases            列出可见知识库  成员
#   PATCH  /workspaces/{wid}/knowledge-bases/{kid}      更新名称描述    admin / contributor
#   DELETE /workspaces/{wid}/knowledge-bases/{kid}      逻辑删除       admin
#
# 实现要求：
#   1. 每个入口先调 get_principal 拿身份，再调 require(principal, 真实 workspace_id, action)；
#      {wid} 只是路径参数，不能当成"已授权"的证明（契约 A4）。
#   2. DELETE 走逻辑删除：写 deleted_at，并清理索引片段（契约 B4 的 ①②③）。
#   3. 删除后 GET 列表不得再返回该库（AUTH-10 / AC-04）。
