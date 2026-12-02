"""클릭 수집 서비스: UA 판별, referrer 정리, 방문자 해시, 저장."""

import hashlib
from datetime import datetime

import pytest

from app.models import Click, Url, User
from app.services import clicks as click_service

UA = {
    "iphone_safari": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.0 Mobile/15E148 Safari/604.1",
    "ipad_safari": "Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1",
    "mac_safari": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.0 Safari/605.1.15",
    "win_chrome": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "android_chrome": "Mozilla/5.0 (Linux; Android 14; SM-S921N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Mobile Safari/537.36",
    "ios_chrome": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) CriOS/129.0.6668.69 Mobile/15E148 Safari/604.1",
    "edge": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36 Edg/129.0.0.0",
    "firefox": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:130.0) Gecko/20100101 Firefox/130.0",
    "samsung": "Mozilla/5.0 (Linux; Android 14; SM-S921N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) SamsungBrowser/25.0 Chrome/121.0.0.0 Mobile Safari/537.36",
    "whale_pc": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Whale/4.28.284.28 Safari/537.36",
    "whale_mobile": "Mozilla/5.0 (Linux; Android 14; SM-S921N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/128.0.0.0 Whale/3.27.0.0 Mobile Safari/537.36",
    "galaxy_tab": "Mozilla/5.0 (Linux; Android 13; SM-X710N) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36",
    "kakaotalk_inapp": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 KAKAOTALK 10.8.0",
    "kakaotalk_scrap": "facebookexternalhit/1.1; kakaotalk-scrap/1.0; +https://devtalk.kakao.com/",
    "slackbot": "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)",
    "discordbot": "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)",
    "googlebot": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
    "curl": "curl/8.5.0",
}


@pytest.mark.parametrize(
    ("ua", "device", "browser"),
    [
        ("iphone_safari", "mobile", "Safari"),
        ("ipad_safari", "tablet", "Safari"),
        ("mac_safari", "desktop", "Safari"),
        ("win_chrome", "desktop", "Chrome"),
        ("android_chrome", "mobile", "Chrome"),
        ("ios_chrome", "mobile", "Chrome"),
        ("edge", "desktop", "Edge"),
        ("firefox", "desktop", "Firefox"),
        ("samsung", "mobile", "Samsung Internet"),
        ("whale_pc", "desktop", "Whale"),
        ("whale_mobile", "mobile", "Whale"),
        ("galaxy_tab", "tablet", "Chrome"),
        ("kakaotalk_inapp", "mobile", "Other"),
        ("kakaotalk_scrap", "bot", "Other"),
        ("slackbot", "bot", "Other"),
        ("discordbot", "bot", "Other"),
        ("googlebot", "bot", "Other"),
        ("curl", "other", "Other"),
    ],
)
def test_parse_device_and_browser(ua, device, browser):
    assert click_service.parse_device_and_browser(UA[ua]) == (device, browser)


def test_parse_empty_user_agent():
    assert click_service.parse_device_and_browser("") == ("other", "Other")


@pytest.mark.parametrize(
    ("referer", "host"),
    [
        ("https://l.instagram.com/?u=https%3A%2F%2Fsnip.com%2FaB3xY9&e=AT0x", "l.instagram.com"),
        ("https://www.YouTube.com/watch?v=abc", "www.youtube.com"),
        ("https://search.naver.com/search.naver?query=%EC%84%9C%EA%B0%95", "search.naver.com"),
        ("http://example.com:8080/path", "example.com"),
        ("https://t.co/xyz", "t.co"),
        (None, None),
        ("", None),
        ("아무거나", None),
        ("http://", None),
        ("http://[::1", None),
    ],
)
def test_referrer_host(referer, host):
    assert click_service.referrer_host(referer) == host


# 2026-09-28 은 2026년 40주차 월요일. 시각은 DB 와 같이 시간대 없는 UTC (12:00 UTC = 21:00 KST).
WHEN = datetime(2026, 9, 28, 12, 0, 0)


def test_visitor_hash_matches_spec_formula():
    ip, ua = "1.2.3.4", UA["win_chrome"]

    expected = hashlib.sha256(f"{ip}{ua}test-salt:2026-W40".encode()).hexdigest()

    assert click_service.visitor_hash(ip, ua, WHEN) == expected
    assert len(expected) == 64


def test_visitor_hash_differs_by_ip_and_user_agent():
    base = click_service.visitor_hash("1.2.3.4", UA["win_chrome"], WHEN)

    assert click_service.visitor_hash("1.2.3.4", UA["win_chrome"], WHEN) == base
    assert click_service.visitor_hash("1.2.3.5", UA["win_chrome"], WHEN) != base
    assert click_service.visitor_hash("1.2.3.4", UA["firefox"], WHEN) != base


def test_visitor_hash_rotates_weekly():
    """같은 방문자라도 주가 바뀌면 다른 해시가 된다 (순 방문자는 주차별 집계)."""
    ip, ua = "1.2.3.4", UA["win_chrome"]
    # 주의 경계는 월요일 00:00 KST = 일요일 15:00 UTC
    same_week = datetime(2026, 10, 4, 14, 59, 59)  # 40주차 일요일 23:59:59 KST
    next_week = datetime(2026, 10, 4, 15, 0, 0)  # 41주차 월요일 00:00:00 KST

    assert click_service.visitor_hash(ip, ua, same_week) == click_service.visitor_hash(
        ip, ua, WHEN
    )
    assert click_service.visitor_hash(ip, ua, next_week) != click_service.visitor_hash(
        ip, ua, WHEN
    )


def test_week_salt_uses_iso_week():
    assert click_service.week_salt(datetime(2026, 1, 1)) == "test-salt:2026-W01"


def test_week_salt_changes_at_monday_midnight_kst():
    """월요일 00~09시 KST 방문과 같은 주의 이후 방문이 같은 salt 를 쓴다 (집계 주와 같은 경계)."""
    monday_0830_kst = datetime(2026, 11, 15, 23, 30, 0)  # UTC 로는 아직 일요일
    monday_1000_kst = datetime(2026, 11, 16, 1, 0, 0)
    sunday_2359_kst = datetime(2026, 11, 15, 14, 59, 59)

    assert click_service.week_salt(monday_0830_kst) == click_service.week_salt(monday_1000_kst)
    assert click_service.week_salt(sunday_2359_kst) != click_service.week_salt(monday_0830_kst)


@pytest.fixture
def url(db_session):
    user = User(username="홍길동")
    db_session.add(user)
    db_session.commit()
    url = Url(user_id=user.id, code="sogang", original_url="https://www.sogang.ac.kr")
    db_session.add(url)
    db_session.commit()
    return url


def test_record_click_saves_row(session_factory, db_session, url):
    clicked_at = datetime(2026, 9, 29, 12, 0, 0)

    click_service.record_click(
        session_factory,
        url_id=url.id,
        clicked_at=clicked_at,
        ip="1.2.3.4",
        user_agent=UA["samsung"],
        referer="https://l.instagram.com/?u=abc",
    )

    click = db_session.query(Click).one()
    assert click.url_id == url.id
    assert click.clicked_at == clicked_at
    assert click.referrer == "l.instagram.com"
    assert click.device == "mobile"
    assert click.browser == "Samsung Internet"
    assert click.visitor_hash == click_service.visitor_hash("1.2.3.4", UA["samsung"], clicked_at)


IN_APP_UA = {
    "kakao_ios": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 KAKAOTALK 10.8.5",
    "kakao_android": "Mozilla/5.0 (Linux; Android 14; SM-S918N; wv) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Version/4.0 Chrome/126.0.6478.71 Mobile Safari/537.36 "
    "KAKAOTALK/10.8.5 (INAPP)",
    "insta_ios": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 Instagram 340.0.3.18.92 (iPhone15,2; iOS 17_5; ko_KR)",
    "insta_android": "Mozilla/5.0 (Linux; Android 14; SM-S918N; wv) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Version/4.0 Chrome/126.0 Mobile Safari/537.36 "
    "Instagram 340.0.0.22.109 Android (34/14; 480dpi; 1080x2340; samsung; SM-S918N)",
    "fb_ios": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 [FBAN/FBIOS;FBAV/470.0.0.40.97;FBLC/ko_KR]",
    "fb_android": "Mozilla/5.0 (Linux; Android 14; SM-S918N; wv) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Version/4.0 Chrome/126.0 Mobile Safari/537.36 "
    "[FB_IAB/FB4A;FBAV/470.0.0.40.97;]",
    "naver_ios": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 NAVER(inapp; search; 2000; 12.6.1)",
    "line_ios": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 Safari Line/14.18.0",
}


@pytest.mark.parametrize(
    ("ua", "expected"),
    [
        (IN_APP_UA["kakao_ios"], "KakaoTalk"),
        (IN_APP_UA["kakao_android"], "KakaoTalk"),
        (IN_APP_UA["insta_ios"], "Instagram"),
        (IN_APP_UA["insta_android"], "Instagram"),
        (IN_APP_UA["fb_ios"], "Facebook"),
        (IN_APP_UA["fb_android"], "Facebook"),
        (IN_APP_UA["naver_ios"], "Naver"),
        (IN_APP_UA["line_ios"], "LINE"),
        (UA["iphone_safari"], None),
        (UA["android_chrome"], None),
        (UA["whale_pc"], None),
        ("", None),
        (None, None),
    ],
)
def test_in_app_name(ua, expected):
    assert click_service.in_app_name(ua) == expected


def test_record_click_saves_in_app_name_without_raw_ua(session_factory, db_session, url):
    click_service.record_click(
        session_factory,
        url_id=url.id,
        clicked_at=datetime(2026, 11, 24, 13, 0, 0),
        ip="1.2.3.4",
        user_agent=IN_APP_UA["kakao_android"],
        referer=None,
    )

    click = db_session.query(Click).one()
    assert click.referrer is None
    assert click.referrer_app == "KakaoTalk"
    stored = [str(getattr(click, c.name)) for c in Click.__table__.columns]
    assert not any("KAKAOTALK/10.8.5" in value for value in stored)


def test_record_click_without_in_app_leaves_referrer_app_empty(session_factory, db_session, url):
    click_service.record_click(
        session_factory,
        url_id=url.id,
        clicked_at=datetime(2026, 11, 24, 13, 0, 0),
        ip="1.2.3.4",
        user_agent=UA["iphone_safari"],
        referer="https://www.google.com/",
    )

    assert db_session.query(Click).one().referrer_app is None


def test_record_click_does_not_store_raw_ip(session_factory, db_session, url):
    click_service.record_click(
        session_factory,
        url_id=url.id,
        clicked_at=datetime(2026, 9, 29),
        ip="203.0.113.77",
        user_agent=UA["win_chrome"],
        referer=None,
    )

    click = db_session.query(Click).one()
    stored = [str(getattr(click, c.name)) for c in Click.__table__.columns]
    assert not any("203.0.113.77" in value for value in stored)
    assert click.referrer is None


def test_record_click_swallows_errors(session_factory, db_session, url, monkeypatch, caplog):
    def broken(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(click_service, "visitor_hash", broken)

    click_service.record_click(
        session_factory,
        url_id=url.id,
        clicked_at=datetime(2026, 9, 29),
        ip="1.2.3.4",
        user_agent="",
        referer=None,
    )

    assert db_session.query(Click).count() == 0
    assert "Failed to record click" in caplog.text
