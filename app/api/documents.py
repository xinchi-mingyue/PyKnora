"""文档接口（契约 D1 第 5～7 条，成员二 + 成员三）。

注意：这 3 条路径跨了两个前缀（.../documents 与 /documents/{did}/versions），
一个固定 prefix 覆盖不了，所以本文件用前缀空、在每条路径上写全路径。
"""

from fastapi import APIRouter

router = APIRouter(prefix="", tags=["documents"])

# TODO(成员二)：第 5、6 条（导入与列表）
#
#   POST /workspaces/{wid}/knowledge-bases/{kid}/documents   导入文档（存来源 + 初始状态）  admin / contributor
#   GET  /workspaces/{wid}/knowledge-bases/{kid}/documents   列出文档                    成员
#
#   请求体（契约 D3）：filename、content（TXT/MD 文本）、source_type="upload"
#   返回（契约 D3）：document_id、version_id、version_no、status（pending/ready/failed）
#   去重：相同规范化内容命中 UNIQUE (document_id, content_sha256)，返回
#         {"result": "unchanged", "version_id": 原版本}，不新建版本（契约 B3 / AC-03）。
#   交接①：2A 写 documents / sources / document_versions；2B 只消费 document_version_id（契约 B1）。
#
# TODO(成员二)：第 7 条
#
#   GET /documents/{did}/versions   查看文档版本   有该文档读权
#
# TODO(成员三)：本文件里与切分/索引相关的实现（写入 indexed_chunks、回传
#   {version_id, status, chunk_count, error}），由成员二落库到 document_versions.parse_status。
