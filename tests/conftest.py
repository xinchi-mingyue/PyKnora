"""测试夹具（契约 C3，成员五维护）。

三个夹具：client / tokens / ids。
ids 现在是空的——需要先造出 A/B 两个工作区的数据才能真正跑越权测试。
"""

import pytest
from fastapi.testclient import TestClient

from app.main import app


@pytest.fixture
def client() -> TestClient:
    """FastAPI 测试客户端。"""
    return TestClient(app)


@pytest.fixture
def tokens() -> dict[str, str]:
    """三个测试身份，值已经是完整的 Authorization 头（含 Bearer 前缀）。"""
    return {
        "user_a": "Bearer a",
        "admin_a": "Bearer admin_a",
        "user_b": "Bearer b",
    }


@pytest.fixture
def ids() -> dict[str, str]:
    """A/B 两个工作区的资源 ID。

    TODO(成员五)：当前为空字典，越权测试还跑不了。补齐顺序：
      1. 建工作区 A、B（workspaces）
      2. 各建一个知识库 → wa、wb、kb_a、kb_b
      3. 导入文档 → doc_a、doc_b；两个版本 → v1_a、v2_a
      4. 建索引代次 → g1、g2；写入 chunks → chunk_a、chunk_b
      5. 造一个已删除文档的旧引用 → deleted_citation
         （契约 C3：AUTH-08/AUTH-10 依赖 citation_b 与 deleted_citation，
           这两个必须真的存在，不能只在断言里写个名字）
      形态：{"wa": ..., "wb": ..., "kb_a": ..., "kb_b": ...,
             "doc_b": ..., "citation_b": ..., "deleted_citation": ...}
    """
    return {}
