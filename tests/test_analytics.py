"""GET /api/links/{linkId}/analytics: 대시보드 지표 일괄 조회."""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.models import Click, Url, User
from app.services import analytics as analytics_service

USER_REQUIRED = {
    "error": {"code": "USER_REQUIRED", "message": "닉네임을 먼저 등록해 주세요.", "field": None}
}
LINK_NOT_FOUND = {
    "error": {"code": "LINK_NOT_FOUND", "message": "존재하지 않는 링크입니다.", "field": None}
}


def now_utc() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@pytest.fixture
def me(db_session):
    user = User(username="홍길동")
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def other(db_session):
    user = User(username="임꺽정")
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def link(db_session, me):
    url = Url(user_id=me.id, code="sogang", original_url="https://www.sogang.ac.kr")
    db_session.add(url)
    db_session.commit()
    return url


def add_click(db_session, url, *, ago=timedelta(0), referrer=None, visitor="v1", referrer_app=None):
    db_session.add(
        Click(
            url_id=url.id,
            clicked_at=now_utc() - ago,
            referrer=referrer,
            referrer_app=referrer_app,
            device="desktop",
            browser="Chrome",
            visitor_hash=visitor,
        )
    )
    db_session.commit()


def get(client, user, link, **params):
    return client.get(
        f"/api/links/{link.id}/analytics", headers={"X-User-Id": str(user.id)}, params=params
    )


# --- 접근 제어 ------------------------------------------------------------


def test_requires_user_header(client, link):
    res = client.get(f"/api/links/{link.id}/analytics")

    assert res.status_code == 401
    assert res.json() == USER_REQUIRED


def test_unknown_link_404(client, me):
    res = client.get("/api/links/9999/analytics", headers={"X-User-Id": str(me.id)})

    assert res.status_code == 404
    assert res.json() == LINK_NOT_FOUND


def test_other_users_link_is_404_not_403(client, link, other):
    """403 을 주면 그 id 의 링크가 존재한다는 사실이 노출된다."""
    res = get(client, other, link)

    assert res.status_code == 404
    assert res.json() == LINK_NOT_FOUND


def test_deleted_link_404(client, db_session, me, link):
    link.deleted_at = now_utc()
    db_session.commit()

    assert get(client, me, link).status_code == 404


# --- 응답 형태 ------------------------------------------------------------


def test_response_shape(client, me, link):
    data = get(client, me, link).json()["data"]

    assert set(data) == {
        "link",
        "generatedAt",
        "summary",
        "referrers",
        "visitTimes",
        "devices",
        "browsers",
    }
    assert data["link"]["id"] == link.id
    assert data["link"]["name"] is None
    assert set(data["summary"]) == {"totalClicks", "uniqueVisitors", "activeVisitors"}
    assert set(data["summary"]["totalClicks"]) == {"value", "changeRate", "trend"}
    assert data["summary"]["activeVisitors"]["windowMinutes"] == 5
    assert set(data["referrers"]) == {"range", "series", "categories"}
    assert set(data["referrers"]["range"]) == {"days", "from", "to"}


def test_empty_link_returns_zeros_not_error(client, me, link):
    """클릭이 하나도 없어도 차트가 그려져야 하므로 빈 배열이 아니라 0 으로 채운다."""
    summary = get(client, me, link).json()["data"]["summary"]

    assert summary["totalClicks"]["value"] == 0
    assert summary["totalClicks"]["trend"] == [0] * 7
    assert summary["uniqueVisitors"]["value"] == 0
    assert summary["activeVisitors"]["value"] == 0


def test_trend_always_has_seven_points(client, db_session, me, link):
    add_click(db_session, link)

    trend = get(client, me, link).json()["data"]["summary"]["totalClicks"]["trend"]

    assert len(trend) == 7
    assert trend[-1] == 1  # 오늘


def test_total_clicks_counts_all_time(client, db_session, me, link):
    add_click(db_session, link)
    add_click(db_session, link, ago=timedelta(days=200))

    assert get(client, me, link).json()["data"]["link"]["totalClicks"] == 2


# --- 순 방문자 / 활성 방문자 ---------------------------------------------


def test_unique_visitors_counts_distinct_hashes(client, db_session, me, link):
    add_click(db_session, link, visitor="a")
    add_click(db_session, link, visitor="a")
    add_click(db_session, link, visitor="b")

    summary = get(client, me, link).json()["data"]["summary"]

    assert summary["totalClicks"]["value"] == 3
    assert summary["uniqueVisitors"]["value"] == 2


def test_active_visitors_only_counts_last_five_minutes(client, db_session, me, link):
    add_click(db_session, link, ago=timedelta(minutes=1), visitor="recent")
    add_click(db_session, link, ago=timedelta(minutes=30), visitor="old")

    assert get(client, me, link).json()["data"]["summary"]["activeVisitors"]["value"] == 1


# --- 유입 경로 ------------------------------------------------------------


def test_null_referrer_is_reported_as_direct(client, db_session, me, link):
    add_click(db_session, link, referrer=None)

    categories = get(client, me, link).json()["data"]["referrers"]["categories"]

    assert categories == [{"name": "Direct", "percentage": 100.0}]


def test_in_app_clicks_are_reported_by_app_name(client, db_session, me, link):
    # 카카오톡: Referer 없음 / 인스타그램: Meta 링크 경유 주소
    # 카카오톡 안에서 네이버를 거쳐 온 클릭은 Naver
    add_click(db_session, link, referrer=None, referrer_app="KakaoTalk")
    add_click(db_session, link, referrer="l.facebook.com", referrer_app="Instagram")
    add_click(db_session, link, referrer="m.blog.naver.com", referrer_app="KakaoTalk")
    add_click(db_session, link, referrer=None)

    categories = get(client, me, link).json()["data"]["referrers"]["categories"]

    assert {c["name"]: c["percentage"] for c in categories} == {
        "KakaoTalk": 25.0,
        "Instagram": 25.0,
        "Naver": 25.0,
        "Direct": 25.0,
    }


def test_referrer_percentages_are_calculated_by_server(client, db_session, me, link):
    for _ in range(3):
        add_click(db_session, link, referrer="instagram.com")
    add_click(db_session, link, referrer="google.com")

    categories = get(client, me, link).json()["data"]["referrers"]["categories"]

    assert categories == [
        {"name": "Instagram", "percentage": 75.0},
        {"name": "Google", "percentage": 25.0},
    ]


def test_referrer_series_covers_seven_days(client, db_session, me, link):
    add_click(db_session, link, referrer="instagram.com")

    series = get(client, me, link).json()["data"]["referrers"]["series"]

    assert len(series) == 7
    assert set(series[0]) == {"date", "day", "items"}
    assert series[-1]["items"] == [{"name": "Instagram", "value": 1}]


def test_referrers_beyond_top_n_are_folded_into_others(client, db_session, me, link):
    for i in range(7):
        # 앞선 것일수록 많이 유입되게 해서 상위 5개가 정해지도록 한다.
        for _ in range(7 - i):
            add_click(db_session, link, referrer=f"site{i}.com")

    data = get(client, me, link).json()["data"]["referrers"]

    today = data["series"][-1]["items"]
    assert today[-1]["name"] == "Others"
    assert today[-1]["value"] == 2 + 1  # site5(2회) + site6(1회)
    # categories 도 series 와 같이 상위 5개 + Others, 합계 100
    assert [c["name"] for c in data["categories"]] == [
        "site0.com",
        "site1.com",
        "site2.com",
        "site3.com",
        "site4.com",
        "Others",
    ]
    assert data["categories"][-1]["percentage"] == 10.7  # 3 / 28
    assert round(sum(c["percentage"] for c in data["categories"]), 1) == 100.0


def test_categories_have_no_others_when_five_or_fewer(client, db_session, me, link):
    for i in range(5):
        add_click(db_session, link, referrer=f"site{i}.com")

    categories = get(client, me, link).json()["data"]["referrers"]["categories"]

    assert len(categories) == 5
    assert "Others" not in [c["name"] for c in categories]


def test_subdomains_of_same_service_are_merged(client, db_session, me, link):
    add_click(db_session, link, referrer="l.instagram.com")
    add_click(db_session, link, referrer="instagram.com")
    add_click(db_session, link, referrer="www.instagram.com")

    data = get(client, me, link).json()["data"]["referrers"]

    assert data["categories"] == [{"name": "Instagram", "percentage": 100.0}]
    assert data["series"][-1]["items"] == [{"name": "Instagram", "value": 3}]


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("instagram.com", "Instagram"),
        ("l.instagram.com", "Instagram"),
        ("m.facebook.com", "Facebook"),
        ("t.co", "X"),
        ("x.com", "X"),
        ("www.youtube.com", "YouTube"),
        ("www.google.com", "Google"),
        ("www.google.co.kr", "Google"),
        ("search.naver.com", "Naver"),
        ("m.blog.naver.com", "Naver"),
        ("everytime.kr", "Everytime"),
        ("www.example.com", "example.com"),
        ("blog.example.com", "blog.example.com"),
        ("notinstagram.com", "notinstagram.com"),  # 접미사만 같다고 묶지 않는다
        ("googleusercontent.com", "googleusercontent.com"),
        (None, "Direct"),
        ("", "Direct"),
    ],
)
def test_referrer_name(host, expected):
    assert analytics_service.referrer_name(host) == expected


@pytest.mark.parametrize(
    ("host", "app", "expected"),
    [
        (None, "KakaoTalk", "KakaoTalk"),  # 카카오톡은 Referer 를 보내지 않는다
        # 인스타그램 링크가 Meta 경유 주소로 남는 경우
        ("l.facebook.com", "Instagram", "Instagram"),
        ("lm.facebook.com", "Instagram", "Instagram"),
        ("l.instagram.com", "Instagram", "Instagram"),
        ("l.facebook.com", "Facebook", "Facebook"),
        ("m.blog.naver.com", "KakaoTalk", "Naver"),  # 다른 사이트 Referer 가 있으면 그 사이트
        ("www.google.com", "Instagram", "Google"),
        (None, None, "Direct"),
        ("l.facebook.com", None, "Facebook"),  # 앱 판별이 없으면 기존대로
    ],
)
def test_referrer_name_with_in_app(host, app, expected):
    assert analytics_service.referrer_name(host, app) == expected


@pytest.mark.parametrize(
    "counts",
    [[1, 1, 1], [2, 1], [7, 6, 5, 4, 3, 3], [1], [999, 1], [1, 1, 1, 1, 1, 1, 1]],
)
def test_percentages_always_sum_to_100(counts):
    result = analytics_service.percentages(counts)

    assert round(sum(result), 1) == 100.0
    assert all(round(p, 1) == p for p in result)


def test_percentages_of_nothing_are_zero():
    assert analytics_service.percentages([0, 0]) == [0.0, 0.0]


# --- 방문 시간대 ----------------------------------------------------------


def test_visit_times_day_granularity_is_default(client, me, link):
    visit_times = get(client, me, link).json()["data"]["visitTimes"]

    assert visit_times["granularity"] == "day"
    assert len(visit_times["series"]) == 7


def test_visit_times_hour_granularity(client, me, link):
    visit_times = get(client, me, link, visitTimeGranularity="hour").json()["data"]["visitTimes"]

    assert visit_times["granularity"] == "hour"
    assert len(visit_times["series"]) == 24
    assert visit_times["series"][0]["label"] == "00"


def test_unknown_granularity_422(client, me, link):
    res = get(client, me, link, visitTimeGranularity="minute")

    assert res.status_code == 422
    assert res.json()["error"]["field"] == "visitTimeGranularity"


# --- 집계 규칙 단위 테스트 (주 경계를 고정해 검증) ------------------------


def test_week_start_is_monday_midnight():
    wednesday = datetime(2026, 9, 30, 15, 30, tzinfo=UTC)

    assert analytics_service.week_start(wednesday) == datetime(2026, 9, 28, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    ("current", "previous", "expected"),
    [(10, 5, 100.0), (5, 10, -50.0), (0, 0, 0.0), (3, 0, 100.0), (0, 4, -100.0)],
)
def test_change_rate(current, previous, expected):
    assert analytics_service.change_rate(current, previous) == expected


def test_change_rate_compares_this_week_to_last_week(db_session, link):
    """이번 주 2건 / 지난 주 1건 → +100%."""
    now = datetime(2026, 9, 30, 12, 0, tzinfo=UTC)  # 수요일
    for ago in (timedelta(days=1), timedelta(days=2), timedelta(days=8)):
        db_session.add(
            Click(
                url_id=link.id,
                clicked_at=(now - ago).replace(tzinfo=None),
                visitor_hash=f"v{ago.days}",
            )
        )
    db_session.commit()

    result = analytics_service.build(db_session, link.id, now=now)

    assert result["summary"]["total_clicks"]["value"] == 2
    assert result["summary"]["total_clicks"]["change_rate"] == 100.0


def _at(local: datetime) -> datetime:
    """KST 시각 -> DB 저장 형식(시간대 없는 UTC)."""
    return local.astimezone(UTC).replace(tzinfo=None)


def test_last_seven_days_start_at_midnight_six_days_ago(db_session, link):
    """지난주 같은 요일의 클릭은 최근 7일(유입 경로·방문 시간대)에 들어가지 않는다."""
    kst = ZoneInfo("Asia/Seoul")
    now = datetime(2026, 11, 9, 12, 0, tzinfo=kst)  # 월요일 12:00 KST
    last_monday_afternoon = datetime(2026, 11, 2, 14, 0, tzinfo=kst)  # now - 7일 보다 늦음
    six_days_ago_midnight = datetime(2026, 11, 3, 0, 30, tzinfo=kst)  # 화요일 00:30
    db_session.add_all(
        [
            Click(url_id=link.id, clicked_at=_at(last_monday_afternoon), referrer="old.com"),
            Click(url_id=link.id, clicked_at=_at(six_days_ago_midnight), referrer="new.com"),
        ]
    )
    db_session.commit()

    result = analytics_service.build(db_session, link.id, now=now)

    referrers = result["referrers"]
    assert referrers["range"]["from"] == date(2026, 11, 3)
    assert referrers["categories"] == [{"name": "new.com", "percentage": 100.0}]
    visit_times = {p["label"]: p["value"] for p in result["visit_times"]["series"]}
    assert visit_times["월"] == 0  # 오늘(월) 막대가 지난주 월요일 클릭으로 부풀지 않는다
    assert visit_times["화"] == 1


def _analytics_duration_count() -> float:
    from app.core.metrics import REGISTRY

    return REGISTRY.get_sample_value("snip_analytics_duration_seconds_count") or 0.0


def test_analytics_call_records_duration(client, me, link):
    # 레지스트리가 모듈 전역이라 다른 테스트의 값이 남아 있으므로 증가분으로 확인한다.
    before = _analytics_duration_count()

    res = get(client, me, link)

    assert res.status_code == 200
    assert _analytics_duration_count() == before + 1


def test_rejected_analytics_call_does_not_record_duration(client, link):
    before = _analytics_duration_count()

    client.get(f"/api/links/{link.id}/analytics")  # X-User-Id 없음 -> 401

    assert _analytics_duration_count() == before


def test_change_rate_compares_same_period_of_last_week(db_session, link):
    """지난주 중 '지금으로부터 7일 전' 이후의 클릭은 비교 대상에서 뺀다."""
    kst = ZoneInfo("Asia/Seoul")
    now = datetime(2026, 11, 11, 12, 0, tzinfo=kst)  # 수요일 12:00 KST
    clicks = [
        (datetime(2026, 11, 10, 10, 0, tzinfo=kst), "this-tue"),  # 이번 주
        (datetime(2026, 11, 3, 10, 0, tzinfo=kst), "last-tue"),  # 지난주 같은 기간 안
        (datetime(2026, 11, 4, 12, 0, tzinfo=kst), "last-wed-noon"),  # 정확히 7일 전 = 경계 밖
        (datetime(2026, 11, 5, 10, 0, tzinfo=kst), "last-thu"),  # 지난주 같은 기간 밖
    ]
    for when, visitor in clicks:
        db_session.add(Click(url_id=link.id, clicked_at=_at(when), visitor_hash=visitor))
    db_session.commit()

    summary = analytics_service.build(db_session, link.id, now=now)["summary"]

    # 이번 주 1건 vs 지난주 같은 기간 1건 -> 0%. 지난주 전체(3건)와 비교하면 -66.67% 였다.
    assert summary["total_clicks"]["value"] == 1
    assert summary["total_clicks"]["change_rate"] == 0.0
    assert summary["unique_visitors"]["change_rate"] == 0.0


# --- 디바이스 / 브라우저 ---------------------------------------------------


def add_ua_click(db_session, url, *, device, browser, ago=timedelta(0)):
    db_session.add(
        Click(
            url_id=url.id,
            clicked_at=now_utc() - ago,
            device=device,
            browser=browser,
            visitor_hash="v",
        )
    )
    db_session.commit()


def test_devices_and_browsers_are_empty_without_clicks(client, me, link):
    data = get(client, me, link).json()["data"]

    assert data["devices"] == {"categories": []}
    assert data["browsers"] == {"categories": []}


def test_device_and_browser_percentages_use_display_names(client, db_session, me, link):
    for _ in range(3):
        add_ua_click(db_session, link, device="mobile", browser="Safari")
    add_ua_click(db_session, link, device="desktop", browser="Chrome")

    data = get(client, me, link).json()["data"]

    assert data["devices"]["categories"] == [
        {"name": "Mobile", "percentage": 75.0},
        {"name": "Desktop", "percentage": 25.0},
    ]
    assert data["browsers"]["categories"] == [
        {"name": "Safari", "percentage": 75.0},
        {"name": "Chrome", "percentage": 25.0},
    ]


def test_unknown_device_and_browser_are_counted_as_others(client, db_session, me, link):
    add_ua_click(db_session, link, device="other", browser="Other")
    add_ua_click(db_session, link, device=None, browser=None)

    data = get(client, me, link).json()["data"]

    assert data["devices"]["categories"] == [{"name": "Others", "percentage": 100.0}]
    assert data["browsers"]["categories"] == [{"name": "Others", "percentage": 100.0}]


def test_device_and_browser_only_count_last_seven_days(client, db_session, me, link):
    add_ua_click(db_session, link, device="mobile", browser="Safari", ago=timedelta(days=10))
    add_ua_click(db_session, link, device="desktop", browser="Chrome")

    data = get(client, me, link).json()["data"]

    assert data["devices"]["categories"] == [{"name": "Desktop", "percentage": 100.0}]
    assert data["browsers"]["categories"] == [{"name": "Chrome", "percentage": 100.0}]


def test_browsers_beyond_top_n_are_folded_into_others(client, db_session, me, link):
    for i in range(7):
        for _ in range(7 - i):
            add_ua_click(db_session, link, device="desktop", browser=f"B{i}")

    categories = get(client, me, link).json()["data"]["browsers"]["categories"]

    assert [c["name"] for c in categories] == ["B0", "B1", "B2", "B3", "B4", "Others"]
    assert categories[-1]["percentage"] == 10.7  # (2 + 1) / 28
    assert round(sum(c["percentage"] for c in categories), 1) == 100.0


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("mobile", "Mobile"),
        ("Desktop", "Desktop"),
        ("tablet", "Tablet"),
        ("bot", "Bot"),
        ("other", "Others"),
        (None, "Others"),
        ("", "Others"),
    ],
)
def test_device_label(value, expected):
    assert analytics_service.device_label(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [("Chrome", "Chrome"), ("Samsung Internet", "Samsung Internet"), ("Other", "Others"), (None, "Others")],
)
def test_browser_label(value, expected):
    assert analytics_service.browser_label(value) == expected