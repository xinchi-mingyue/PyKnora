"""PyKnora Day2 应用入口。

职责（契约 C1）：只创建 FastAPI 实例、挂载 5 个 router、提供 /health。
不写任何业务逻辑——业务实现在各成员自己的 api/*.py 里。
"""

from fastapi import FastAPI

from app.api import citations, documents, knowledge_bases, search, workspaces

app = FastAPI(title="PyKnora")

app.include_router(workspaces.router)
app.include_router(knowledge_bases.router)
app.include_router(documents.router)
app.include_router(search.router)
app.include_router(citations.router)


@app.get("/health")
def health() -> dict[str, str]:
    """存活探针：只证明服务已起来，不碰数据库。"""
    return {"status": "ok"}
