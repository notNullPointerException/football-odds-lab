# -*- coding: utf-8 -*-
"""全局异常兜底：用户只看得到「人话」，系统细节只进日志。

原则（用户 2026-12-07 定）：
- 任何系统错误都不能原样返回给用户；
- 话术统一引导用户联系客服，客服再转给开发者处理；
- 业务自己写的中文 detail（例如「联赛没有可用模型」）原样保留，不要覆盖；
- 框架默认英文（Not Found / Method Not Allowed）和 5xx 的英文内部错误，
  对外统一换成中文。
"""
import re

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from loguru import logger
from starlette.exceptions import HTTPException as StarletteHTTPException

SERVER_ERROR_MSG = "系统繁忙，请稍后再试；如持续出现，请联系客服处理"
VALIDATION_ERROR_MSG = "请求参数有误，请刷新页面后重试；如持续出现，请联系客服处理"

# 框架自带的英文默认文案：只有这些才翻译；业务自定义的英文也保持原样，
# 避免把第三方/上游有意义的提示改掉（真正要防的是 5xx 内部细节）。
_DEFAULT_HTTP_DETAILS = {
    "Not Found": "你访问的页面或接口不存在",
    "Method Not Allowed": "请求方式不正确",
}

_CJK_RE = re.compile(r"[一-鿿]")


def _client_detail(exc: StarletteHTTPException):
    detail = exc.detail
    if not isinstance(detail, str):
        # FastAPI 参数校验默认是数组；走到这里说明不是我们的业务文案
        return SERVER_ERROR_MSG if exc.status_code >= 500 else VALIDATION_ERROR_MSG
    if detail in _DEFAULT_HTTP_DETAILS:
        return _DEFAULT_HTTP_DETAILS[detail]
    if exc.status_code >= 500 and not _CJK_RE.search(detail):
        # 5xx 的英文内部错误（数据库/上游异常等）一律吞掉，只留中文兜底
        return SERVER_ERROR_MSG
    return detail


async def validation_exception_handler(request: Request,
                                       exc: RequestValidationError) -> JSONResponse:
    logger.warning(
        f"[api] 参数校验失败 {request.method} {request.url.path}: {exc.errors()}")
    return JSONResponse(status_code=422, content={"detail": VALIDATION_ERROR_MSG})


async def http_exception_handler(request: Request,
                                 exc: StarletteHTTPException) -> JSONResponse:
    return JSONResponse(
        status_code=exc.status_code,
        content={"detail": _client_detail(exc)},
        headers=getattr(exc, "headers", None),
    )


async def unhandled_exception_handler(request: Request,
                                      exc: Exception) -> JSONResponse:
    logger.exception(
        f"[api] 未捕获异常 {request.method} {request.url.path}: {exc}")
    return JSONResponse(status_code=500, content={"detail": SERVER_ERROR_MSG})


def register_exception_handlers(app: FastAPI) -> None:
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    # Exception 处理器由 Starlette 的 ServerErrorMiddleware 兜住，覆盖所有未捕获异常
    app.add_exception_handler(Exception, unhandled_exception_handler)
