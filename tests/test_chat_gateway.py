"""stub 网关的输出约定。"""

from app.services.chat_gateway import ABSTAIN_MESSAGE, StubGateway


def test_stub_uses_first_evidence():
    text = StubGateway().generate("q", [{"content": "员工每月 15 日发薪"}])
    assert text == "根据 [E1]：员工每月 15 日发薪。"


def test_stub_can_emit_bad_marker(monkeypatch):
    monkeypatch.setenv("STUB_CITATION", "E9")
    text = StubGateway().generate("q", [{"content": "证据"}])
    assert "[E9]" in text


def test_stub_without_evidence_returns_abstain():
    assert StubGateway().generate("q", []) == ABSTAIN_MESSAGE
