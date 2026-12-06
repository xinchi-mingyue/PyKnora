"""PyKnora 应用入口。

职责（契约 C1）：只创建 FastAPI 实例、挂载 router、提供 /health 与 /healthz、
统一错误响应体与请求追踪（契约 A2/A4/A5）。不写任何业务逻辑——业务实现在各成员自己的 api/*.py 里。
"""

import logging
import os
import re
import time
import uuid
from pathlib import Path

import psycopg
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import errors
from app.api import (
    agent_runs,
    auth,
    citations,
    conversations,
    documents,
    generations,
    jobs,
    knowledge_bases,
    search,
    workspaces,
)
from app.logging_setup import configure_logging, request_id_var

# 日志格式必须在第一个 logger 真正输出之前装好；放在这里而不是 __main__，
# 是为了 `uvicorn app.main:app` 与测试导入两条路径表现一致。
configure_logging()

logger = logging.getLogger(__name__)

# Day04：前端静态页目录。可由 FRONTEND_DIR 覆盖，方便换构建产物或测试。
FRONTEND_DIR = Path(
    os.environ.get("FRONTEND_DIR") or Path(__file__).resolve().parents[1] / "frontend"
)

app = FastAPI(title="PyKnora")

# 契约 A4：客户端传来的请求 ID 只接受 8～64 位字母、数字、下划线、连字符。
_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


def _request_id(request: Request) -> str:
    """取当前请求的 request_id；理论上中间件一定已设置。"""
    return getattr(request.state, "request_id", "")


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """为每个请求分配可追踪的 X-Request-ID（契约 A4），并让它贯穿日志。

    合法入站值原样沿用，否则生成 UUID4；响应头回填，错误体由处理器追加。

    同时往 `request.state` 放两样东西供下游使用：
    - `request_id`：SSE 生成器在响应返回后才开始跑，那时已离开本函数的栈，
      必须靠显式传参（见 conversations.create_message），否则日志里会是 `rid=-`。
    - `request_started_at`：问答链路的 TTFT 要从**请求进入**算起，而不是从
      "检索开始"算——用户感受到的等待包含建运行、鉴权、查会话这些步骤。
    """
    incoming = request.headers.get("X-Request-ID", "")
    request_id = incoming if _REQUEST_ID_RE.fullmatch(incoming) else str(uuid.uuid4())
    request.state.request_id = request_id
    request.state.request_started_at = time.perf_counter()
    request_id_var.set(request_id)

    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        # 交给 unhandled_exception_handler 收口；这里只保证异常也有访问日志
        elapsed_ms = int((time.perf_counter() - started) * 1000)
        logger.exception(
            "http method=%s path=%s status=500 elapsed_ms=%d",
            request.method,
            request.url.path,
            elapsed_ms,
        )
        raise

    elapsed_ms = int((time.perf_counter() - started) * 1000)
    # StreamingResponse 的 elapsed_ms 只到"响应头就绪"，body 还在后面流式发送。
    # 那一截的真实耗时由 chat 的 run 日志（total_ms）给出，这里标 stream=true 以免误读。
    #
    # 不能只靠 isinstance：BaseHTTPMiddleware 的 call_next 返回的是内部包装类，
    # 原始的 StreamingResponse 判断不到（实测 SSE 请求被记成 stream=False）。
    streaming = isinstance(response, StreamingResponse) or response.headers.get(
        "content-type", ""
    ).startswith("text/event-stream")
    logger.info(
        "http method=%s path=%s status=%d elapsed_ms=%d stream=%s",
        request.method,
        request.url.path,
        response.status_code,
        elapsed_ms,
        streaming,
    )

    response.headers["X-Request-ID"] = request_id
    return response


def _error_response(
    request: Request, status_code: int, body: dict, headers: dict | None = None
) -> JSONResponse:
    """统一给错误体补 request_id，并保证响应头存在（契约 A4）。"""
    request_id = _request_id(request)
    content = dict(body)
    content["request_id"] = request_id
    response_headers = dict(headers or {})
    response_headers["X-Request-ID"] = request_id
    return JSONResponse(
        status_code=status_code, content=content, headers=response_headers
    )


@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """统一错误体为 {"code": ..., "message": ..., "request_id": ...}（契约 A2/A4）。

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

    return _error_response(
        request, exc.status_code, body, headers=getattr(exc, "headers", None)
    )


@app.exception_handler(RequestValidationError)
async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    """请求体/路径参数校验失败也按契约 A2/A4 返回 {code, message, request_id}。

    FastAPI 默认会返回 {"detail": [...]}，与统一错误体不一致；
    这里收敛成 validation_error，细节只进日志。
    """
    return _error_response(
        request,
        422,
        {"code": "validation_error", "message": "请求参数校验失败"},
    )


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """未捕获异常统一兜底为 500，不回显堆栈（契约 A2/A4）。"""
    logger.exception(
        "未捕获异常：request_id=%s",
        _request_id(request),
        exc_info=(type(exc), exc, exc.__traceback__),
    )
    return _error_response(
        request,
        500,
        {"code": "internal_error", "message": "服务器内部错误"},
    )


app.include_router(auth.router)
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


@app.get("/healthz")
def healthz() -> dict[str, str]:
    """就绪探针：额外确认数据库可用（契约 A5）。

    注意：不能通过 `Depends(get_db)` 做检查，否则连接失败会先被依赖解析抛出，
    变成 500 `internal_error`；这里在端点内部用短连接执行 SELECT 1 并自行转成 503。
    """
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        raise errors.api_error(503, "dependency_unavailable", "数据库不可用")
    try:
        with (
            psycopg.connect(dsn, connect_timeout=3) as conn,
            conn.cursor() as cur,
        ):
            cur.execute("SELECT 1")
    except (psycopg.Error, OSError):
        logger.exception("健康检查失败：数据库不可用")
        raise errors.api_error(503, "dependency_unavailable", "数据库不可用")
    return {"status": "ok", "database": "ok"}


# ---------------------------------------------------------------- 前端同源托管
#
# 契约 D1：前端由 FastAPI 同源托管，浏览器不跨源，因此不启用 CORS。
# 只挂两个入口，**不做 catch-all**：捕获所有路径会把 API 的 404 变成返回 index.html，
# 既有测试（test_api_contract 等）对未知路径的 404 断言会失效。
#
# 目录不存在时（比如只跑后端测试的环境）不挂载，`GET /` 仍返回 404。


def _mount_frontend(application: FastAPI, directory: Path) -> None:
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    index = directory / "index.html"
    if not index.is_file():
        return

    # /static/* 指向同一目录：成员二的 index.html 里引用的是 /static/styles.css、/static/app.js
    application.mount("/static", StaticFiles(directory=str(directory)), name="static")

    @application.get("/", include_in_schema=False)
    def frontend_index() -> FileResponse:
        return FileResponse(index)


_mount_frontend(app, FRONTEND_DIR)
