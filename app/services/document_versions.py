"""文档版本服务（成员二 + 成员三交接点）。

职责：
- 写 `sources` 与 `document_versions`（2A 负责）
- 判断当前版本、生成新版本号
- 处理删除的四步顺序（见契约 §2 B4）

注意：交接①的边界是——2A 产出 `document_version_id`，2B 消费它去切分建索引。
2B 不自行插入 `documents` 或 `sources`。
"""

# TODO(成员二)：实现 create_source() / create_version() / delete_document_cascade()
