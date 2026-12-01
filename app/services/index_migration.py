"""索引代次迁移服务（成员三）。

职责：
- 创建新代次 G2（`index_generations`，status=building）
- 构建完成后校验，通过则原子切换 `knowledge_bases.active_generation_id`
- 失败保持 G1 继续服务，G2 标记 failed
- 回滚：把指针切回旧代次（**回滚不解除删除/撤权屏蔽**）

调用方：成员二的知识库接口（admin 才能触发）。
"""

# TODO(成员三)：实现 create_generation() / validate_generation() / activate_generation() / rollback()
