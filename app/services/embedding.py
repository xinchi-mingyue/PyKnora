"""Embedding 客户端（Day02 遗留 N4，FR-006 的"语义"那一半）。

职责只有一句：文本 → 向量。不碰数据库、不做检索、不决定开关以外的任何策略。

服务端：本机 ollama（http://127.0.0.1:11434），模型 nomic-embed-text，768 维。
选它的理由：本机推理、不联网、不花钱，断网也能跑演示；向量维度固定，
与迁移 008 的 vector(768) 对得上。

开关（环境变量，默认值都是"关闭"）：
    EMBEDDING_ENABLED   "1" 才启用；其余一律关闭
    EMBEDDING_URL       默认 http://127.0.0.1:11434
    EMBEDDING_MODEL     默认 nomic-embed-text
    EMBEDDING_DIMS      默认 768，只用于**校验**服务端返回的维度

失败口径（重要）：
    embedding 是**增强**，不是入库的前提。服务没起、超时、维度不对，一律返回 None 并打日志，
    调用方照常走字面检索。宁可这一批没有向量，也不能让上传因为 ollama 没开而失败。

为什么用 urllib 而不是 httpx / requests：
    这个模块在 Celery worker 进程里也会被 import，依赖越少越好；只发一个 POST，
    标准库足够。
"""

from __future__ import annotations

import json
import logging
import math
import os
import urllib.error
import urllib.request

import app.config  # noqa: F401  # 导入即加载 .env

logger = logging.getLogger(__name__)

DEFAULT_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "nomic-embed-text"
DEFAULT_DIMS = 768
TIMEOUT_SECONDS = 30
BATCH_SIZE = 32


def is_enabled() -> bool:
    """总开关。每次调用都读环境变量，方便测试用 monkeypatch 切换，不需要重启进程。"""
    return os.environ.get("EMBEDDING_ENABLED", "0").strip() == "1"


def model_name() -> str:
    return (os.environ.get("EMBEDDING_MODEL") or DEFAULT_MODEL).strip()


def _url() -> str:
    return (os.environ.get("EMBEDDING_URL") or DEFAULT_URL).rstrip("/")


def _dims() -> int:
    try:
        return int(os.environ.get("EMBEDDING_DIMS") or DEFAULT_DIMS)
    except ValueError:
        return DEFAULT_DIMS


def _check_vector(vector: object, dims: int) -> bool:
    if not isinstance(vector, list) or len(vector) != dims:
        return False
    return all(isinstance(x, (int, float)) and math.isfinite(x) for x in vector)


def embed_texts(texts: list[str]) -> list[list[float]] | None:
    """批量向量化：`POST /api/embed`。任何失败都返回 None，不抛异常。

    调用方拿到 None 时的正确反应是"这批先不算向量，照常走字面检索"，
    而不是把整个入库任务判为失败。
    """
    texts = [t if isinstance(t, str) else "" for t in texts]
    if not texts:
        return []
    if not is_enabled():
        return None

    dims = _dims()
    vectors: list[list[float]] = []
    try:
        for start in range(0, len(texts), BATCH_SIZE):
            batch = texts[start : start + BATCH_SIZE]
            request = urllib.request.Request(
                f"{_url()}/api/embed",
                data=json.dumps({"model": model_name(), "input": batch}).encode(
                    "utf-8"
                ),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
                payload = json.loads(response.read().decode("utf-8"))
            embeddings = payload.get("embeddings")
            if not isinstance(embeddings, list) or len(embeddings) != len(batch):
                raise ValueError("embedding 服务返回的向量数量与输入不一致")
            for vector in embeddings:
                if not _check_vector(vector, dims):
                    raise ValueError(
                        f"embedding 维度与 EMBEDDING_DIMS={dims} 不一致，"
                        f"实际 {len(vector) if isinstance(vector, list) else type(vector).__name__}"
                    )
                vectors.append([float(x) for x in vector])
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
        logger.warning("[embedding] 向量化失败，本批降级为无向量：%s", exc)
        return None
    return vectors


def embed_query(text: str) -> list[float] | None:
    """单条查询的向量；未启用或失败返回 None（调用方退回纯字面检索）。"""
    vectors = embed_texts([text])
    return vectors[0] if vectors else None
