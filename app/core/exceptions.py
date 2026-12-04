"""공통 에러 응답: { "error": { code, message, field } }"""

import logging

from fastapi import FastAPI, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.routing import Match

from app.core.metrics import UNHANDLED_EXCEPTIONS

logger = logging.getLogger(__name__)

# 요청 위치를 나타내는 loc 접두사. field 에는 실제 필드명만 남긴다.
_LOC_PREFIXES = {"body", "query", "path", "header", "cookie"}

# 스키마 검증기에서 이 타입으로 올린 에러는 메시지를 사용자에게 그대로 보여 준다.
USER_MESSAGE_ERROR_TYPE = "user_message"
_DEFAULT_VALIDATION_MESSAGE = "요청 값이 올바르지 않습니다."
_INVALID_BODY_MESSAGE = "요청 본문이 올바른 JSON 형식이 아닙니다."

# FastAPI 가 본문을 읽지 못했을 때(UTF-8 이 아닌 인코딩 등) 올리는 400 의 detail 문구.
_FASTAPI_BODY_PARSE_DETAIL = "There was an error parsing the body"

# 405 응답의 Allow 를 만들 때 확인하는 메서드 (TRACE · CONNECT 는 쓰지 않는다)
_HTTP_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")


class AppError(Exception):
    def __init__(self, status_code: int, code: str, message: str, field: str | None = None):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.field = field


def error_response(
    status_code: int,
    code: str,
    message: str,
    field: str | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content={"error": {"code": code, "message": message, "field": field}},
        headers=headers,
    )


async def _app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    return error_response(exc.status_code, exc.code, exc.message, exc.field)


async def _validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    first = exc.errors()[0] if exc.errors() else {}
    if first.get("type") == "json_invalid":
        # loc 에는 필드명 대신 JSON 파싱 실패 위치(숫자)가 들어 있으므로 field 를 비운다.
        return error_response(422, "VALIDATION_ERROR", _INVALID_BODY_MESSAGE)
    loc = [str(p) for p in first.get("loc", ()) if p not in _LOC_PREFIXES]
    field = ".".join(loc) or None
    if first.get("type") == USER_MESSAGE_ERROR_TYPE:
        ctx = first.get("ctx", {})
        return error_response(
            ctx.get("status_code", 422), ctx.get("code", "VALIDATION_ERROR"), first["msg"], field
        )
    return error_response(422, "VALIDATION_ERROR", _DEFAULT_VALIDATION_MESSAGE, field)


async def _http_error_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    if exc.status_code == 400 and exc.detail == _FASTAPI_BODY_PARSE_DETAIL:
        return error_response(422, "VALIDATION_ERROR", _INVALID_BODY_MESSAGE)
    # 명세에 없는 프레임워크 수준 에러(존재하지 않는 경로, 허용되지 않은 메서드 등)
    # 프레임워크가 붙인 헤더는 그대로 전달하고, 405 는 Allow 를 바로잡는다 (RFC 9110, #95)
    headers = dict(exc.headers or {})
    if exc.status_code == 405:
        headers["Allow"] = _allowed_methods(request)
    return error_response(
        exc.status_code, f"HTTP_{exc.status_code}", str(exc.detail), headers=headers or None
    )


def _allowed_methods(request: Request) -> str:
    """이 경로에서 실제로 처리되는 메서드 목록.

    Starlette 는 경로가 맞는 첫 라우트의 메서드만 Allow 에 넣는다.
    /api/links 처럼 GET · POST 가 다른 함수면 한쪽이 빠지므로, 메서드마다 맞는 라우트가 있는지 본다.
    """
    allowed = []
    for method in _HTTP_METHODS:
        scope = {**request.scope, "method": method}
        if any(route.matches(scope)[0] == Match.FULL for route in request.app.router.routes):
            allowed.append(method)
    return ", ".join(allowed)


class _UnhandledErrorMiddleware(BaseHTTPMiddleware):
    """예상 못 한 예외를 500 INTERNAL_ERROR 로 바꾼다.

    add_exception_handler(Exception, ...) 로 등록하면 가장 바깥 미들웨어에서 처리되어
    CORS 헤더가 빠진다. 그러면 브라우저에서는 500 대신 CORS 에러로 보이므로,
    CORS 미들웨어보다 안쪽에 두려고 미들웨어로 처리한다.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        try:
            return await call_next(request)
        except Exception as exc:
            UNHANDLED_EXCEPTIONS.labels(type(exc).__name__).inc()
            # 접근 로그와 같은 필드를 함께 남긴다. 에러 로그만 봐도 어느 API 에서 났는지 알 수 있고,
            # route(라우트 템플릿)로 묶으면 단축 코드마다 갈라지지 않는다.
            # 라우터가 경로를 매칭한 뒤 scope 에 route 를 넣으므로 call_next 이후에는 읽을 수 있다.
            route = getattr(request.scope.get("route"), "path", "__unmatched__")
            logger.exception(
                "Unhandled error on %s %s",
                request.method,
                request.url.path,
                extra={
                    "method": request.method,
                    "path": request.url.path,
                    "route": route,
                    "status": 500,
                },
            )
            return error_response(500, "INTERNAL_ERROR", "서버 오류가 발생했습니다.")


def register_exception_handlers(app: FastAPI) -> None:
    """CORS 등 다른 미들웨어보다 먼저 호출해야 500 응답도 그 미들웨어를 거친다."""
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)
    app.add_middleware(_UnhandledErrorMiddleware)
