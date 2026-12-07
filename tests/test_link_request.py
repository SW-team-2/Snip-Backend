"""POST /api/links 요청 스키마(LinkCreateRequest) 검증 규칙."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.core.exceptions import register_exception_handlers
from app.schemas.link import LinkCreateRequest


def _make_app() -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)

    @app.post("/links")
    def echo(body: LinkCreateRequest):
        return {
            "originalUrl": body.original_url,
            "customCode": body.custom_code,
            "expiresAt": body.expires_at.isoformat() if body.expires_at else None,
            "name": body.name,
        }

    return app


client = TestClient(_make_app())
URL = "https://www.sogang.ac.kr/path?utm_source=instagram"


def post(**body):
    return client.post("/links", json=body)


def assert_error(res, status_code, code, message, field):
    assert res.status_code == status_code
    assert res.json() == {"error": {"code": code, "message": message, "field": field}}


# --- 정상 ---------------------------------------------------------------


def test_minimal_request():
    res = post(originalUrl=URL)

    assert res.status_code == 200
    assert res.json() == {"originalUrl": URL, "customCode": None, "expiresAt": None, "name": None}


def test_full_request():
    res = post(originalUrl=URL, customCode="sw-team_2", expiresAt="2099-12-31T23:59:59Z")

    assert res.status_code == 200
    assert res.json()["customCode"] == "sw-team_2"
    assert res.json()["expiresAt"] == "2099-12-31T23:59:59+00:00"


def test_null_optional_fields():
    res = post(originalUrl=URL, customCode=None, expiresAt=None)

    assert res.status_code == 200


# --- 5. originalUrl → 400 INVALID_URL -----------------------------------


@pytest.mark.parametrize("url", ["http://example.com", "HTTPS://Example.com/a?b=c#d"])
def test_http_and_https_allowed(url):
    assert post(originalUrl=url).status_code == 200


@pytest.mark.parametrize(
    "url", ["ftp://example.com", "javascript:alert(1)", "mailto:a@b.com", "file:///etc/passwd"]
)
def test_non_http_scheme_400(url):
    assert_error(
        post(originalUrl=url),
        400,
        "INVALID_URL",
        "http 또는 https 로 시작하는 URL 이어야 합니다.",
        "originalUrl",
    )


@pytest.mark.parametrize("url", ["hello", "www.example.com", ""])
def test_no_scheme_400(url):
    res = post(originalUrl=url)

    assert res.status_code == 400
    assert res.json()["error"]["code"] == "INVALID_URL"


@pytest.mark.parametrize("url", ["http://", "https:///path", "http://exa mple.com", "http://[::1"])
def test_malformed_url_400(url):
    assert_error(
        post(originalUrl=url), 400, "INVALID_URL", "올바른 URL 형식이 아닙니다.", "originalUrl"
    )


def test_url_length_boundary():
    base = "https://example.com/"
    ok = base + "a" * (2048 - len(base))
    too_long = ok + "a"

    assert post(originalUrl=ok).status_code == 200
    assert_error(
        post(originalUrl=too_long),
        400,
        "INVALID_URL",
        "URL은 2048자 이하여야 합니다.",
        "originalUrl",
    )


def test_url_is_trimmed():
    res = post(originalUrl=f"  {URL}  ")

    assert res.json()["originalUrl"] == URL


def test_missing_url_422():
    res = post(customCode="abcd")

    assert_error(res, 422, "VALIDATION_ERROR", "요청 값이 올바르지 않습니다.", "originalUrl")


def test_non_string_url_422():
    res = post(originalUrl=123)

    assert res.status_code == 422
    assert res.json()["error"]["field"] == "originalUrl"


# --- 2. customCode 형식 → 400 INVALID_CODE_FORMAT -----------------------


@pytest.mark.parametrize("code", ["abcd", "a" * 10, "AbC-123_x", "____"])
def test_valid_custom_code(code):
    assert post(originalUrl=URL, customCode=code).status_code == 200


@pytest.mark.parametrize(
    "code", ["abc", "a" * 11, "a" * 16, "서강대학교", "my link", "hello!", "a/b/c", ""]
)
def test_invalid_custom_code_400(code):
    assert_error(
        post(originalUrl=URL, customCode=code),
        400,
        "INVALID_CODE_FORMAT",
        "코드는 영문, 숫자, _, - 를 사용해 4~10자로 입력해 주세요.",
        "customCode",
    )


def test_code_max_length_matches_db_column():
    """코드 최대 길이가 DB 컬럼보다 길면 검증은 통과하고 저장에서 500 이 난다 (v0.4.1 까지의 버그).

    로컬 기본 테스트 DB(SQLite)는 VARCHAR 길이를 강제하지 않아
    요청 테스트로는 잡히지 않으므로 직접 비교한다.
    """
    from app.models import Url
    from app.schemas.link import CODE_MAX_LENGTH

    assert CODE_MAX_LENGTH == Url.__table__.c.code.type.length


# --- 3. 예약어 → 409 CODE_ALREADY_EXISTS ---------------------------------


@pytest.mark.parametrize("code", ["docs", "redoc", "healthz", "metrics", "DOCS", "Healthz"])
def test_reserved_code_409(code):
    assert_error(
        post(originalUrl=URL, customCode=code),
        409,
        "CODE_ALREADY_EXISTS",
        "이미 사용 중인 코드입니다.",
        "customCode",
    )


def test_code_containing_reserved_word_is_allowed():
    assert post(originalUrl=URL, customCode="mydocs").status_code == 200


# --- 4. expiresAt → 422 --------------------------------------------------


def test_past_expires_at_422():
    assert_error(
        post(originalUrl=URL, expiresAt="2020-01-01T00:00:00Z"),
        422,
        "VALIDATION_ERROR",
        "만료 시각은 현재 이후여야 합니다.",
        "expiresAt",
    )


def test_now_is_rejected():
    now = datetime.now(UTC).isoformat()

    assert post(originalUrl=URL, expiresAt=now).status_code == 422


def test_naive_expires_at_is_treated_as_utc():
    res = post(originalUrl=URL, expiresAt="2099-12-31T23:59:59")

    assert res.json()["expiresAt"] == "2099-12-31T23:59:59+00:00"


def test_offset_expires_at_is_converted_to_utc():
    res = post(originalUrl=URL, expiresAt="2099-12-31T23:59:59+09:00")

    assert res.json()["expiresAt"] == "2099-12-31T14:59:59+00:00"


def test_naive_past_in_kst_sense_is_judged_as_utc():
    # 시간대 없는 값은 UTC 로 보므로, "지금부터 5시간 뒤(UTC)"는 미래로 판정된다.
    later = (datetime.now(UTC) + timedelta(hours=5)).replace(tzinfo=None).isoformat()

    assert post(originalUrl=URL, expiresAt=later).status_code == 200


def test_invalid_expires_at_format_422():
    res = post(originalUrl=URL, expiresAt="내일")

    assert res.status_code == 422
    assert res.json()["error"]["field"] == "expiresAt"


# --- 6. name (링크 이름) → 422 VALIDATION_ERROR (#110) ---------------------


def test_name_is_trimmed():
    res = post(originalUrl=URL, name="  인스타 프로필 링크 ")

    assert res.json()["name"] == "인스타 프로필 링크"


@pytest.mark.parametrize("name", [None, "", "   ", "\t\n"])
def test_empty_name_becomes_none(name):
    res = post(originalUrl=URL, name=name)

    assert res.status_code == 200
    assert res.json()["name"] is None


def test_name_length_boundary():
    assert post(originalUrl=URL, name="가" * 50).json()["name"] == "가" * 50
    # 길이는 앞뒤 공백을 지운 뒤 잰다.
    assert post(originalUrl=URL, name=" " + "가" * 50 + " ").status_code == 200
    assert_error(
        post(originalUrl=URL, name="가" * 51),
        422,
        "VALIDATION_ERROR",
        "링크 이름은 50자 이하여야 합니다.",
        "name",
    )


@pytest.mark.parametrize("name", ["a\x00b", "인스타\n링크", "a\x7fb"])
def test_name_with_control_char_422(name):
    assert_error(
        post(originalUrl=URL, name=name),
        422,
        "VALIDATION_ERROR",
        "링크 이름에 사용할 수 없는 문자가 있습니다.",
        "name",
    )


def test_non_string_name_422():
    res = post(originalUrl=URL, name=123)

    assert res.status_code == 422
    assert res.json()["error"]["field"] == "name"


def test_name_max_length_matches_db_column():
    # 테스트 DB(SQLite)는 VARCHAR 길이를 강제하지 않으므로 직접 비교한다.
    from app.models import Url
    from app.schemas.link import LINK_NAME_MAX_LENGTH

    assert LINK_NAME_MAX_LENGTH == Url.__table__.c.name.type.length
