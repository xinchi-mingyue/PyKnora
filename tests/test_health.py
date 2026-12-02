"""冒烟测试：服务起来且 /health 可用。"""


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}
