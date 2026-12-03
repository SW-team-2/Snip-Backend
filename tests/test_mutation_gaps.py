"""mutation test(#88) 에서 살아남은 변이를 잡는 보강 테스트.

1차 실행에서 코드를 바꿔도 기존 테스트가 통과한 부분: 값의 정확성·경계·필터·정렬을 직접 검사한다.
"""

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app.core.config import get_settings
from app.models import Click, Url, User
from app.schemas.link import LinkCreateRequest
from app.services import analytics, clicks, links
from app.services import summary as summary_service

KST = ZoneInfo("Asia/Seoul")
NOW = datetime(2026, 12, 2, 12, 0, tzinfo=KST)  # 수요일 12:00 KST


def _utc(local: datetime) -> datetime:
    return local.astimezone(UTC).replace(tzinfo=None)


@pytest.fixture
def me(db_session):
    user = User(username="변이테스트")
    db_session.add(user)
    db_session.commit()
    return user


@pytest.fixture
def link(db_session, me):
    url = Url(user_id=me.id, code="mut001", original_url="https://www.sogang.ac.kr/a?b=1")
    db_session.add(url)
    db_session.commit()
    return url


def _click(db_session, url, local: datetime, **fields):
    db_session.add(Click(url_id=url.id, clicked_at=_utc(local), **fields))
    db_session.commit()


@pytest.fixture(autouse=True)
def fresh_cache():
    summary_service.clear_cache()
    yield
    summary_service.clear_cache()


# ---------- services/analytics.py ----------


def test_referrer_name_ignores_trailing_dot():
    assert analytics.referrer_name("l.instagram.com.") == "Instagram"


def test_percentages_give_leftover_to_largest_remainder():
    # 5:1:1 → 71.428 / 14.285 / 14.285. 남은 0.2 는 버림 폭이 큰 두 번째·세 번째에 간다.
    assert analytics.percentages([5, 1, 1]) == [71.4, 14.3, 14.3]


def test_change_rate_rounds_to_two_decimals():
    assert analytics.change_rate(1, 3) == -66.67


def test_build_counts_only_this_link(db_session, me, link):
    other = Url(user_id=me.id, code="mut002", original_url="https://example.com")
    db_session.add(other)
    db_session.commit()
    _click(db_session, other, NOW - timedelta(minutes=1), visitor_hash="v")

    result = analytics.build(db_session, link.id, now=NOW)

    assert result["summary"]["total_clicks"]["value"] == 0
    assert result["summary"]["active_visitors"] == {"value": 0, "window_minutes": 5}


def test_active_visitors_counts_distinct_visitors_from_window_start(db_session, link):
    window_start = NOW - timedelta(minutes=analytics.ACTIVE_WINDOW_MINUTES)
    _click(db_session, link, window_start, visitor_hash="edge")  # 경계 시각 포함
    _click(db_session, link, NOW - timedelta(minutes=1), visitor_hash="a")
    _click(db_session, link, NOW - timedelta(minutes=1), visitor_hash="a")
    _click(db_session, link, NOW - timedelta(minutes=1), visitor_hash="b")

    active = analytics.build(db_session, link.id, now=NOW)["summary"]["active_visitors"]

    assert active == {"value": 3, "window_minutes": 5}


def test_unique_visitor_change_rate_uses_last_week_visitors(db_session, link):
    _click(db_session, link, NOW - timedelta(hours=1), visitor_hash="a")
    _click(db_session, link, NOW - timedelta(days=7, hours=1), visitor_hash="a")
    _click(db_session, link, NOW - timedelta(days=7, hours=2), visitor_hash="b")

    visitors = analytics.build(db_session, link.id, now=NOW)["summary"]["unique_visitors"]

    assert visitors["value"] == 1
    assert visitors["change_rate"] == -50.0


def test_daily_trend_counts_every_click_and_visitor(db_session, link):
    six_days_ago = datetime.combine(NOW.date() - timedelta(days=6), datetime.min.time(), KST)
    _click(db_session, link, six_days_ago, visitor_hash="a")  # 최근 7일 시작 경계 포함
    _click(db_session, link, NOW - timedelta(hours=2), visitor_hash="a")
    _click(db_session, link, NOW - timedelta(hours=1), visitor_hash="b")

    summary = analytics.build(db_session, link.id, now=NOW)["summary"]

    assert summary["total_clicks"]["trend"] == [1, 0, 0, 0, 0, 0, 2]
    assert summary["unique_visitors"]["trend"] == [1, 0, 0, 0, 0, 0, 2]


def test_trend_days_use_display_timezone(db_session, link):
    # 오늘 01:00 KST = 어제 16:00 UTC. 날짜는 KST 기준으로 오늘에 들어가야 한다.
    _click(db_session, link, NOW.replace(hour=1), visitor_hash="a")

    result = analytics.build(db_session, link.id, now=NOW)

    assert result["summary"]["total_clicks"]["trend"][-1] == 1
    assert result["referrers"]["range"] == {
        "days": 7,
        "from": date(2026, 11, 26),
        "to": date(2026, 12, 2),
    }


def test_hour_granularity_counts_each_click(db_session, link):
    _click(db_session, link, NOW.replace(hour=10, minute=5))
    _click(db_session, link, NOW.replace(hour=10, minute=40))

    series = analytics.build(db_session, link.id, "hour", now=NOW)["visit_times"]["series"]

    assert {"label": "10", "value": 2} in series
    assert sum(point["value"] for point in series) == 2


def test_referrer_series_reports_zero_for_days_without_clicks(db_session, link):
    _click(db_session, link, NOW - timedelta(hours=1), referrer="instagram.com")

    series = analytics.build(db_session, link.id, now=NOW)["referrers"]["series"]

    assert series[0]["items"] == [{"name": "Instagram", "value": 0}]
    assert series[-1]["items"] == [{"name": "Instagram", "value": 1}]


# ---------- services/clicks.py ----------


def test_week_salt_uses_kst_week_regardless_of_server_timezone():
    monday_0100_kst = datetime(2026, 11, 29, 16, 0)  # UTC 로는 일요일
    monday_1200_kst = datetime(2026, 11, 30, 3, 0)

    assert clicks.week_salt(monday_0100_kst) == clicks.week_salt(monday_1200_kst)
    assert clicks.week_salt(monday_0100_kst).endswith("2026-W49")


# ---------- services/links.py ----------


def test_create_link_gives_up_after_repeated_collisions(client, me, monkeypatch):
    monkeypatch.setattr(links, "generate_code", lambda: "docs")  # 예약어 → 매번 다시 뽑는다

    res = client.post(
        "/api/links", json={"originalUrl": "https://example.com"}, headers={"X-User-Id": str(me.id)}
    )

    assert res.status_code == 500
    assert res.json() == {
        "error": {
            "code": "INTERNAL_ERROR",
            "message": "단축 코드를 발급하지 못했습니다. 다시 시도해 주세요.",
            "field": None,
        }
    }


def test_short_url_has_single_slash(monkeypatch):
    monkeypatch.setattr(get_settings(), "short_base_url", "https://snip.example/")

    assert links.build_short_url("abc1") == "https://snip.example/abc1"


def test_link_status_keeps_timezone_of_aware_expiry():
    expires = datetime(2026, 1, 1, 9, 0, tzinfo=KST)  # = 00:00 UTC
    url = Url(expires_at=expires)

    assert links.link_status(url, now=datetime(2026, 1, 1, 5, 0, tzinfo=UTC)) == "expired"
    assert links.link_status(url, now=datetime(2025, 12, 31, 23, 0, tzinfo=UTC)) == "active"


def test_list_links_defaults_to_first_page_of_twenty(db_session, me):
    for i in range(21):
        db_session.add(Url(user_id=me.id, code=f"def{i:03d}", original_url="https://e.com"))
    db_session.commit()

    items, total = links.list_links(db_session, me)

    assert total == 21
    assert len(items) == 20


def test_list_links_breaks_ties_by_newest_id(db_session, me):
    same_time = datetime(2026, 9, 1, 12, 0)
    created = []
    for code in ("tie001", "tie002", "tie003"):
        url = Url(user_id=me.id, code=code, original_url="https://e.com", created_at=same_time)
        db_session.add(url)
        db_session.commit()
        created.append(url.id)

    items, _ = links.list_links(db_session, me, sort="createdAtAsc")

    assert [item.id for item in items] == sorted(created, reverse=True)


# ---------- services/summary.py ----------


def _analytics_data() -> dict:
    days = [date(2026, 11, 26) + timedelta(days=i) for i in range(7)]
    return {
        "summary": {
            "total_clicks": {"value": 9, "change_rate": 12.5, "trend": [0, 1, 0, 2, 0, 3, 4]},
            "unique_visitors": {"value": 4, "change_rate": -20.0},
        },
        "referrers": {
            "range": {"days": 7, "from": days[0], "to": days[-1]},
            "series": [
                {"date": day, "day": analytics.WEEKDAY_KO[day.weekday()], "items": []}
                for day in days
            ],
            "categories": [{"name": "Instagram\n", "percentage": 60.0}],
        },
        "devices": {"categories": [{"name": "Mobile", "percentage": 100.0}]},
        "browsers": {"categories": [{"name": "Chrome", "percentage": 100.0}]},
        "visit_times": {
            "series": [
                {"label": "00", "value": 0},
                {"label": "01", "value": 1},
                {"label": "02", "value": 0},
                {"label": "03", "value": 4},
            ]
        },
    }


def test_build_facts_exact_shape():
    link = Url(original_url="https://www.Sogang.ac.kr/private?token=1")

    facts = summary_service.build_facts(_analytics_data(), link)

    assert facts == {
        "linkHost": "www.sogang.ac.kr",
        "period": {"from": "2026-11-26", "to": "2026-12-02"},
        "thisWeek": {
            "clicks": 9,
            "clicksChangeRatePercent": 12.5,
            "uniqueVisitors": 4,
            "uniqueVisitorsChangeRatePercent": -20.0,
        },
        "last7Days": {
            "totalClicks": 10,
            "daily": [
                {"date": "2026-11-26", "day": "목", "clicks": 0},
                {"date": "2026-11-27", "day": "금", "clicks": 1},
                {"date": "2026-11-28", "day": "토", "clicks": 0},
                {"date": "2026-11-29", "day": "일", "clicks": 2},
                {"date": "2026-11-30", "day": "월", "clicks": 0},
                {"date": "2026-12-01", "day": "화", "clicks": 3},
                {"date": "2026-12-02", "day": "수", "clicks": 4},
            ],
        },
        "referrers": [{"name": "Instagram", "percent": 60.0}],
        "devices": [{"name": "Mobile", "percent": 100.0}],
        "browsers": [{"name": "Chrome", "percent": 100.0}],
        # 클릭 있는 시간만, 많은 순 (값 1 도 포함)
        "peakHours": [{"hour": "03시", "clicks": 4}, {"hour": "01시", "clicks": 1}],
    }


def test_build_facts_rejects_mismatched_trend_length():
    data = _analytics_data()
    data["summary"]["total_clicks"]["trend"] = [1, 2]

    with pytest.raises(ValueError):
        summary_service.build_facts(data, Url(original_url="https://e.com"))


def test_user_prompt_keeps_korean_as_is():
    prompt = summary_service.build_user_prompt({"day": "월"})

    assert prompt == '링크의 최근 7일 통계(JSON)\n<data>\n{"day": "월"}\n</data>'


def test_clean_drops_symbols_without_replacement():
    assert summary_service._clean("a<b>\nc") == "abc"


def test_link_without_host_has_no_host():
    assert summary_service._link_host(Url(original_url="https:///no-host")) is None


class _Block:
    def __init__(self, text=None, type_=None):
        if type_ is not None:
            self.type = type_
        self.text = text


class _Recorder:
    def __init__(self, content):
        self.content = content
        self.calls = []
        self.messages = self

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self

    # create() 가 돌려준 객체를 응답으로 쓴다 (response.content)


def test_call_claude_sends_system_prompt_and_user_message():
    client = _Recorder([_Block("  요약  ", "text")])
    facts = {"a": 1}

    text = summary_service._call_claude(client, "model-x", facts)

    assert text == "요약"
    assert client.calls == [
        {
            "model": "model-x",
            "max_tokens": summary_service.MAX_TOKENS,
            "system": summary_service.SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": summary_service.build_user_prompt(facts)}],
        }
    ]


def test_call_claude_skips_blocks_without_text_type():
    client = _Recorder([_Block("무시"), _Block("생각", "thinking"), _Block("본문", "text")])

    assert summary_service._call_claude(client, "m", {}) == "본문"


def test_call_claude_without_text_block_returns_empty():
    client = _Recorder([_Block("생각", "thinking")])

    assert summary_service._call_claude(client, "m", {}) == ""


def test_cache_entry_expires_exactly_at_ttl():
    summary_service._cache_put(1, now=0, ttl=10, text="a", created=datetime(2026, 12, 1))

    assert summary_service._cache_get(1, 9.99) is not None
    assert summary_service._cache_get(1, 10) is None


def test_cache_keeps_one_second_ttl():
    summary_service._cache_put(1, now=0, ttl=1, text="a", created=datetime(2026, 12, 1))

    assert summary_service._cache_get(1, 0) is not None


def test_make_client_uses_key_and_timeout(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

    client = summary_service.make_client("sk-ant-test")

    assert client.api_key == "sk-ant-test"
    assert client.timeout == summary_service.API_TIMEOUT_SECONDS


def test_get_summary_without_client_message(db_session, link):
    with pytest.raises(summary_service.AppError) as exc:
        summary_service.get_summary(db_session, link, None)

    assert (exc.value.status_code, exc.value.code, exc.value.message) == (
        503,
        "SUMMARY_NOT_CONFIGURED",
        "AI 요약 기능이 아직 설정되지 않았어요.",
    )


def test_get_summary_sends_hourly_peaks_for_given_time(db_session, link, fake_claude):
    _click(db_session, link, NOW.replace(hour=10, minute=30))

    summary_service.get_summary(db_session, link, fake_claude, now=NOW)

    prompt = fake_claude.calls[0]["messages"][0]["content"]
    assert '"peakHours": [{"hour": "10시", "clicks": 1}]' in prompt


# ---------- schemas/link.py ----------


def test_original_url_is_trimmed():
    assert LinkCreateRequest(originalUrl="  https://e.com  ").original_url == "https://e.com"
