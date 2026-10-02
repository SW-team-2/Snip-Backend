"""에러 응답 규약.

실패 응답은 항상 다음 형식을 따른다.

    { "error": { "code": ..., "message": ..., "field": ... } }
"""
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse


class ApiError(Exception):
    def __init__(self, status_code: int, code: str, message: str, field: str | None = None):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.field = field


# 자주 쓰는 에러
def user_required() -> ApiError:
    return ApiError(401, "USER_REQUIRED", "닉네임을 먼저 등록해 주세요.")


def link_not_found() -> ApiError:
    # 소유자가 아닌 경우에도 403이 아니라 404를 반환한다.
    # 403을 주면 해당 id의 링크 존재 여부가 노출된다.
    return ApiError(404, "LINK_NOT_FOUND", "존재하지 않는 링크입니다.")


def _body(code: str, message: str, field: str | None = None) -> dict:
    return {"error": {"code": code, "message": message, "field": field}}


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=_body(exc.code, exc.message, exc.field),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        loc = first.get("loc") or []
        field = str(loc[-1]) if loc else None
        return JSONResponse(
            status_code=422,
            content=_body("VALIDATION_ERROR", "요청 값이 올바르지 않습니다.", field),
        )
