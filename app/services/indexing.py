"""索引构建服务（成员三）。

职责：
- 内容变更判定（SHA-256，口径见契约议题二：规范化内容）
- 文本切分，为每个片段记录 `source_position`（字符区间 + 章节标题）
- 写入 `indexed_chunks`

调用方：`app/api/documents.py`（导入文档后触发）
被依赖：`app/services/index_migration.py`
"""

# TODO(成员三)：实现 classify_change() 与 build_chunks()，接口见契约 §3 C2
