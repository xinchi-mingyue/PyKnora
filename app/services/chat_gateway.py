"""问答生成网关（Day03）。

默认 `StubGateway`：不调用任何外部模型，输出完全确定，供测试与评测使用。
真实模型后续通过 `CHAT_PROVIDER=openai` 接入，**不作为评测基线**。
"""

from __future__ import annotations

import os
from typing import Protocol

ABSTAIN_MESSAGE = "根据当前知识库中的资料，无法确认这个问题的答案。"


class ChatGateway(Protocol):
    def generate(self, question: str, evidences: list[dict]) -> str: ...


class StubGateway:
    """确定性 stub：有证据时只引用 E1，方便断言。"""

    def generate(self, question: str, evidences: list[dict]) -> str:
        if not evidences:
            return ABSTAIN_MESSAGE
        marker = (os.environ.get("STUB_CITATION") or "E1").strip() or "E1"
        text = str(evidences[0].get("content", ""))[:40]
        return f"根据 [{marker}]：{text}。"


def get_gateway() -> ChatGateway:
    provider = (os.environ.get("CHAT_PROVIDER") or "stub").strip().lower()
    if provider == "stub":
        return StubGateway()
    raise NotImplementedError(f"CHAT_PROVIDER={provider!r} 尚未接入；Day03 只提供 stub")
