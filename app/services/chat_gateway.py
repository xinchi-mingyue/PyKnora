"""问答生成网关（Day03 起，Day04 增加流式接口）。

默认 `StubGateway`：不调用任何外部模型，输出完全确定，供测试与评测使用。
真实模型通过 `CHAT_PROVIDER=openai` 接入是**可选项**（契约 B8），默认不启用；
配置了但不可用时不静默回退 stub，由管线发 `run_failed(dependency_unavailable)`。

流式约定（契约 B8）：
- `iter_tokens()` 与 `generate()` 必须语义一致（同一 question/evidences 得到同一文本）；
- 取消由调用方在**每次取 token 之前**检查，本模块不处理取消；
- 真模型接入时也走同一个 `iter_tokens`，不另写一套流式逻辑。
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from typing import Protocol

ABSTAIN_MESSAGE = "根据当前知识库中的资料，无法确认这个问题的答案。"

# stub 每次产出的字符数：让 SSE 可观察，又不至于把响应拆得过于零碎。
_STUB_TOKEN_CHARS = 6


class ChatGateway(Protocol):
    #: 生成层标识，写进 usage.provider（契约 B3），用于证明是 Mock 还是真模型
    name: str

    def generate(self, question: str, evidences: list[dict]) -> str: ...

    def iter_tokens(self, question: str, evidences: list[dict]) -> Iterator[str]: ...


class StubGateway:
    """确定性 stub：有证据时只引用 E1，方便断言。"""

    name = "stub"

    def generate(self, question: str, evidences: list[dict]) -> str:
        if not evidences:
            return ABSTAIN_MESSAGE
        marker = (os.environ.get("STUB_CITATION") or "E1").strip() or "E1"
        text = str(evidences[0].get("content", ""))[:40]
        return f"根据 [{marker}]：{text}。"

    def iter_tokens(self, question: str, evidences: list[dict]) -> Iterator[str]:
        """先算出完整答案，再按固定长度切片——保证与 generate() 文本一致。"""
        text = self.generate(question, evidences)
        for start in range(0, len(text), _STUB_TOKEN_CHARS):
            yield text[start : start + _STUB_TOKEN_CHARS]


def get_gateway() -> ChatGateway:
    provider = (os.environ.get("CHAT_PROVIDER") or "stub").strip().lower()
    if provider == "stub":
        return StubGateway()
    raise NotImplementedError(
        f"CHAT_PROVIDER={provider!r} 尚未接入；真实模型是可选增强，默认评测基线为 stub"
    )
