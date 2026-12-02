"""统一错误构造（契约 D2）。

main.py 的异常处理器会把 `HTTPException.detail` 里的 dict 提到响应顶层，
这里只负责拼出 `{"code": ..., "message": ...}`，避免每个路由手抄一遍。
"""

from fastapi import HTTPException


def api_error(status_code: int, code: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=status_code, detail={"code": code, "message": message}
    )


def invalid_input(message: str) -> HTTPException:
    return api_error(400, "invalid_input", message)


def not_found(message: str = "资源不存在") -> HTTPException:
    return api_error(404, "not_found", message)


def forbidden(message: str = "当前角色无权执行该操作") -> HTTPException:
    return api_error(403, "forbidden", message)


def conflict(message: str) -> HTTPException:
    return api_error(409, "conflict", message)


def unsupported_media_type(message: str) -> HTTPException:
    return api_error(415, "unsupported_media_type", message)


def payload_too_large(message: str) -> HTTPException:
    return api_error(413, "payload_too_large", message)
