"""Property-based test (Hypothesis): 무작위 입력에도 항상 지켜져야 할 규칙 (#90).

예시 입력 위주 테스트가 놓치는 예상 밖 입력을 검사한다.
API 를 거치는 테스트는 예제 수를 줄여 전체 실행 시간을 관리한다.
"""

import string
import unicodedata
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError

from app.models import User
from app.schemas.link import (
    CODE_MAX_LENGTH,
    CODE_MIN_LENGTH,
    ORIGINAL_URL_MAX_LENGTH,
    RESERVED_CODES,
    LinkCreateRequest,
)
from app.schemas.user import UserCreateRequest
from app.services import analytics, clicks, links, summary

KST = ZoneInfo("Asia/Seoul")
CODE_CHARS = string.ascii_letters + string.digits + "_-"
DEVICES = {"mobile", "desktop", "tablet", "bot", "other"}
BROWSERS = {"Chrome", "Safari", "Edge", "Firefox", "Samsung Internet", "Whale", "Other"}

# client fixture 는 테스트 함수마다 한 번 만들어져 예제끼리 DB 를 공유한다.
# 여기서는 상태와 무관하게 "500 이 없다" 만 검사하므로 상관없다.
API = settings(
    max_examples=50,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)


@pytest.fixture
def me(db_session):
    user = User(username="속성테스트")
    db_session.add(user)
    db_session.commit()
    return user


def _error_code(exc: ValidationError) -> str | None:
    return exc.errors()[0].get("ctx", {}).get("code")


def _assert_common_error(res) -> None:
    body = res.json()
    assert set(body) == {"error"}
    assert set(body["error"]) == {"code", "message", "field"}


# ---------- 자동 단축 코드 ----------


def test_generate_code_is_six_alphanumerics():
    # generate_code 는 secrets 로 뽑으므로 Hypothesis 로 입력을 만들 수 없다. 대신 많이 뽑아 본다.
    for _ in range(2000):
        code = links.generate_code()
        assert len(code) == links.AUTO_CODE_LENGTH == 6
        assert set(code) <= set(string.ascii_letters + string.digits)


# ---------- 사용자 지정 코드 ----------


def _expected_code_ok(value: str) -> bool:
    return (
        CODE_MIN_LENGTH <= len(value) <= CODE_MAX_LENGTH
        and all(c in CODE_CHARS for c in value)
        and value.lower() not in RESERVED_CODES
    )


@given(st.text(max_size=CODE_MAX_LENGTH + 3) | st.text(CODE_CHARS, max_size=CODE_MAX_LENGTH + 3))
def test_custom_code_accepts_only_pattern(value):
    req = {"originalUrl": "https://example.com", "customCode": value}
    if _expected_code_ok(value):
        assert LinkCreateRequest(**req).custom_code == value
    else:
        with pytest.raises(ValidationError) as exc:
            LinkCreateRequest(**req)
        assert _error_code(exc.value) in {"INVALID_CODE_FORMAT", "CODE_ALREADY_EXISTS"}


@given(st.sampled_from(sorted(RESERVED_CODES)), st.data())
def test_reserved_code_rejected_in_any_case(reserved, data):
    mixed = "".join(
        c.upper() if data.draw(st.booleans(), label=f"upper[{i}]") else c
        for i, c in enumerate(reserved)
    )
    with pytest.raises(ValidationError) as exc:
        LinkCreateRequest(originalUrl="https://example.com", customCode=mixed)
    assert _error_code(exc.value) == "CODE_ALREADY_EXISTS"


# ---------- URL 검증 ----------

_url_like = st.builds(
    lambda scheme, host, rest: f"{scheme}{host}{rest}",
    st.sampled_from(["http://", "https://", "HTTP://", "ftp://", "javascript:", "", "//"]),
    st.text(max_size=20),
    st.text(max_size=40),
)


@API
@given(url=st.text(max_size=60) | _url_like)
def test_any_original_url_gets_no_500(client, me, url):
    res = client.post(
        "/api/links", json={"originalUrl": url}, headers={"X-User-Id": str(me.id)}
    )

    assert res.status_code in {201, 400, 422}
    if res.status_code == 201:
        saved = res.json()["data"]["originalUrl"]
        assert saved.lower().startswith(("http://", "https://"))
        assert len(saved) <= ORIGINAL_URL_MAX_LENGTH
    else:
        _assert_common_error(res)


@settings(max_examples=20)
@given(extra=st.integers(1, 3000))
def test_too_long_url_rejected(extra):
    base = "https://example.com/"
    url = base + "a" * (ORIGINAL_URL_MAX_LENGTH - len(base) + extra)

    with pytest.raises(ValidationError) as exc:
        LinkCreateRequest(originalUrl=url)
    assert _error_code(exc.value) == "INVALID_URL"


def _has_control_char(value: str) -> bool:
    return any(unicodedata.category(c) == "Cc" for c in value)


_with_control = st.tuples(
    st.text(max_size=10),
    st.characters(categories=["Cc"]),
    st.text(max_size=10),
).map("".join)


@pytest.mark.xfail(reason="#93", strict=True)
@given(path=_with_control)
def test_accepted_url_has_no_control_chars(path):
    # 운영 DB(Postgres) 는 NUL(\x00) 이 든 문자열을 저장하지 못해 500 이 된다.
    try:
        req = LinkCreateRequest(originalUrl=f"https://example.com/{path}")
    except ValidationError:
        return
    assert not _has_control_char(req.original_url)


@pytest.mark.xfail(reason="#93", strict=True)
@given(name=_with_control)
def test_accepted_nickname_has_no_control_chars(name):
    try:
        req = UserCreateRequest(name=f"닉네임{name}")
    except ValidationError:
        return
    assert not _has_control_char(req.name)


# ---------- 이름 정리 (AI 요약 프롬프트) ----------


@given(value=st.text() | st.integers() | st.none(), limit=st.integers(0, 80))
def test_clean_removes_symbols_and_limits_length(value, limit):
    cleaned = summary._clean(value, limit)

    assert len(cleaned) <= limit
    assert not any(c in cleaned for c in "\r\n\t<>{}\"'`/\\")
    assert all(c.isalnum() or c in "_.- " for c in cleaned)


# ---------- 유입 경로 파싱 ----------


@given(st.none() | st.text() | st.builds(lambda h: f"https://{h}/x", st.text()))
def test_referrer_host_never_raises(referer):
    host = clicks.referrer_host(referer)

    assert host is None or (isinstance(host, str) and host != "")
    if host is not None:
        # IPv6 zone id(% 뒤) 는 urlsplit 이 대소문자를 그대로 둔다 (예: "A://%A" -> "%A").
        name = host.partition("%")[0]
        assert name == name.lower()


# ---------- UA 파싱 ----------


@given(st.text(max_size=300) | st.none())
def test_parse_user_agent_returns_known_labels(user_agent):
    device, browser = clicks.parse_device_and_browser(user_agent)

    assert device in DEVICES
    assert browser in BROWSERS


# ---------- 방문자 주차 (#57) ----------

_utc_times = st.datetimes(
    min_value=datetime(2000, 1, 3), max_value=datetime(2099, 12, 1), timezones=st.just(UTC)
)


@given(when=_utc_times, offset=st.timedeltas(timedelta(0), timedelta(days=7, microseconds=-1)))
def test_same_kst_week_same_salt(when, offset):
    monday = analytics.week_start(when.astimezone(KST))
    inside = monday + offset

    assert clicks.week_salt(inside) == clicks.week_salt(when)
    assert clicks.visitor_hash("1.2.3.4", "ua", inside) == clicks.visitor_hash(
        "1.2.3.4", "ua", when
    )
    # 경계 바로 앞(지난주 일요일 23:59:59.999999 KST) 은 다른 주다.
    assert clicks.week_salt(monday - timedelta(microseconds=1)) != clicks.week_salt(when)


@given(when=_utc_times)
def test_naive_time_is_utc(when):
    assert clicks.week_salt(when.replace(tzinfo=None)) == clicks.week_salt(when)


# ---------- 비율 ----------


@given(st.lists(st.integers(0, 10**9), min_size=1, max_size=12))
def test_percentages_sum_to_100(counts):
    result = analytics.percentages(counts)
    total = sum(counts)

    assert len(result) == len(counts)
    assert all(0.0 <= value <= 100.0 for value in result)
    tenths = [round(value * 10) for value in result]
    assert all(value * 10 == pytest.approx(t) for value, t in zip(result, tenths, strict=True))
    if total == 0:
        assert result == [0.0] * len(counts)
        return
    # 0.1 단위 합이 정확히 1000. float 로 더하면 99.99999999999999 가 될 수 있어 반올림해 본다.
    assert sum(tenths) == 1000
    assert round(sum(result), 1) == 100.0
    for count, value in zip(counts, result, strict=True):
        assert abs(value - count * 100 / total) < 0.1 + 1e-9
        if count == 0:
            assert value == 0.0


# ---------- 증감률 ----------


@given(current=st.integers(0, 10**12), previous=st.integers(0, 10**12))
def test_change_rate_never_raises(current, previous):
    rate = analytics.change_rate(current, previous)

    assert isinstance(rate, float)
    if previous == 0:
        assert rate == (100.0 if current > 0 else 0.0)
        return
    # 소수 둘째 자리 반올림(openapi changeRate):
    # 아주 작은 변화는 0 이 될 수 있지만 부호는 뒤집히지 않는다.
    exact = (current - previous) / previous * 100
    assert abs(rate - exact) <= 0.005 + 1e-9
    if current > previous:
        assert rate >= 0
    elif current < previous:
        assert rate <= 0
    else:
        assert rate == 0.0


# ---------- 목록 offset · 범위 밖 id (#56) ----------


@API
@given(
    page=st.integers(1, 10**30),
    page_size=st.integers(1, 100),
    sort=st.sampled_from(["createdAtDesc", "createdAtAsc", "clicksDesc"]),
)
def test_list_any_page_no_500(client, me, page, page_size, sort):
    res = client.get(
        "/api/links",
        params={"page": page, "pageSize": page_size, "sort": sort},
        headers={"X-User-Id": str(me.id)},
    )

    assert res.status_code == 200
    data = res.json()["data"]
    assert data["page"] == page
    if (page - 1) * page_size >= data["total"]:
        assert data["items"] == []


@API
@given(link_id=st.integers(-(10**30), 10**30))
def test_any_link_id_no_500(client, me, link_id):
    headers = {"X-User-Id": str(me.id)}
    for res in (
        client.get(f"/api/links/{link_id}/analytics", headers=headers),
        client.delete(f"/api/links/{link_id}", headers=headers),
    ):
        assert res.status_code in {404, 422}
        _assert_common_error(res)


@API
@given(user_id=st.integers(-(10**30), 10**30).map(str) | st.text(string.printable.strip()))
def test_any_user_header_no_500(client, user_id):
    res = client.get("/api/links", headers={"X-User-Id": user_id})

    assert res.status_code == 401
    _assert_common_error(res)
