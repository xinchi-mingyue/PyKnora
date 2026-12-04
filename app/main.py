"""PyKnora Day2 应用入口。

职责（契约 C1）：只创建 FastAPI 实例、挂载 5 个 router、提供 /health、
统一错误响应体（契约 D2）。不写任何业务逻辑——业务实现在各成员自己的 api/*.py 里。
"""

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.api import (
    agent_runs,
    citations,
    conversations,
    documents,
    generations,
    jobs,
    knowledge_bases,
    search,
    workspaces,
)

app = FastAPI(title="PyKnora")


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """统一错误体为 {"code": ..., "message": ...}（契约 D2）。

    - detail 是 dict（如 {"code": "unauthenticated", "message": "..."}）：提到顶层返回
    - detail 是字符串（含路由不存在的默认 "Not Found"）：包装成 {"code": "error", "message": 原文}
    - status_code 保持不变
    """
    detail = exc.detail
    if isinstance(detail, dict):
        body: dict = dict(detail)
        body.setdefault("code", "error")
        body.setdefault("message", "")
    else:
        body = {"code": "error", "message": str(detail)}

    return JSONResponse(
        status_code=exc.status_code,
        content=body,
        headers=getattr(exc, "headers", None),
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """请求体/路径参数校验失败也按契约 D2 返回 {code, message}。

    FastAPI 默认会返回 {"detail": [...]}，与 D2 的统一错误体不一致；
    这里收敛成 validation_error，细节只进日志。
    """
    return JSONResponse(
        status_code=422,
        content={"code": "validation_error", "message": "请求参数校验失败"},
    )


app.include_router(workspaces.router)
app.include_router(knowledge_bases.router)
app.include_router(documents.router)
app.include_router(search.router)
app.include_router(citations.router)
app.include_router(generations.router)
app.include_router(conversations.router)
app.include_router(agent_runs.router)
app.include_router(jobs.router)


@app.get("/health")
def health() -> dict[str, str]:
    """存活探针：只证明服务已起来，不碰数据库。"""
    return {"status": "ok"}
