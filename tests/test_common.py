import pytest
from fastapi import FastAPI, Query
from fastapi.testclient import TestClient

from app.core.exceptions import AppError, register_exception_handlers
from app.schemas.common import CamelModel, DataResponse


class Item(CamelModel):
    original_url: str
    total_clicks: int


def _make_app() -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)

    @app.get("/item", response_model=DataResponse[Item])
    def get_item():
        return DataResponse(data=Item(original_url="https://example.com", total_clicks=3))

    @app.post("/item", response_model=DataResponse[Item])
    def post_item(item: Item):
        return DataResponse(data=item)

    @app.get("/limited")
    def limited(page_size: int = Query(20, ge=1, le=100, alias="pageSize")):
        return {"ok": True}

    @app.get("/app-error")
    def app_error():
        raise AppError(404, "LINK_NOT_FOUND", "존재하지 않는 링크입니다.")

    @app.get("/boom")
    def boom():
        raise RuntimeError("unexpected")

    return app


client = TestClient(_make_app(), raise_server_exceptions=False)


def test_success_is_wrapped_in_data_with_camel_case():
    res = client.get("/item")

    assert res.status_code == 200
    assert res.json() == {"data": {"originalUrl": "https://example.com", "totalClicks": 3}}


def test_request_body_accepts_camel_case():
    res = client.post("/item", json={"originalUrl": "https://a.com", "totalClicks": 1})

    assert res.status_code == 200
    assert res.json()["data"]["originalUrl"] == "https://a.com"


def test_body_validation_error_format():
    res = client.post("/item", json={"originalUrl": "https://a.com"})

    assert res.status_code == 422
    assert res.json() == {
        "error": {
            "code": "VALIDATION_ERROR",
            "message": "요청 값이 올바르지 않습니다.",
            "field": "totalClicks",
        }
    }


INVALID_BODY = {
    "error": {
        "code": "VALIDATION_ERROR",
        "message": "요청 본문이 올바른 JSON 형식이 아닙니다.",
        "field": None,
    }
}


@pytest.mark.parametrize("body", [b"hello", b'{"originalUrl": "https://a.com"'])
def test_malformed_json_body(body):
    res = client.post("/item", content=body, headers={"Content-Type": "application/json"})

    assert res.status_code == 422
    assert res.json() == INVALID_BODY


def test_non_utf8_body():
    body = '{"originalUrl": "홍길동", "totalClicks": 1}'.encode("cp949")

    res = client.post("/item", content=body, headers={"Content-Type": "application/json"})

    assert res.status_code == 422
    assert res.json() == INVALID_BODY


def test_query_validation_error_reports_field():
    res = client.get("/limited", params={"pageSize": 0})

    assert res.status_code == 422
    assert res.json()["error"]["field"] == "pageSize"


def test_app_error_format():
    res = client.get("/app-error")

    assert res.status_code == 404
    assert res.json() == {
        "error": {"code": "LINK_NOT_FOUND", "message": "존재하지 않는 링크입니다.", "field": None}
    }


def test_unknown_route_uses_error_format():
    res = client.get("/no-such-path")

    assert res.status_code == 404
    assert set(res.json()["error"]) == {"code", "message", "field"}


def test_unhandled_error_returns_internal_error():
    res = client.get("/boom")

    assert res.status_code == 500
    assert res.json()["error"]["code"] == "INTERNAL_ERROR"
