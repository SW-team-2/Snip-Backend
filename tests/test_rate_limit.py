"""IP 별 요청 제한 (#75): 한도 초과 429, 404 연속 차단 · 해제, 예외 경로, 프록시 뒤 IP 판별."""

import pytest
from fastapi.testclient import TestClient
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from app.core.metrics import REGISTRY
from app.main import app, rate_limiter
from app.models import Url, User


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock():
    """앱의 요청 제한을 켜고 시계를 고정한다. 테스트가 끝나면 원래대로 돌린다."""
    saved = (rate_limiter.enabled, rate_limiter.clock)
    fake = FakeClock()
    rate_limiter.enabled = True
    rate_limiter.clock = fake
    rate_limiter.reset()
    try:
        yield fake
    finally:
        rate_limiter.enabled, rate_limiter.clock = saved
        rate_limiter.reset()


@pytest.fixture
def link(db_session):
    user = User(username="홍길동")
    db_session.add(user)
    db_session.commit()
    db_session.add(Url(user_id=user.id, code="sogang", original_url="https://www.sogang.ac.kr"))
    db_session.commit()


def get(client, path, **headers):
    return client.get(path, headers=headers, follow_redirects=False)


def limited_count(reason: str) -> float:
    return REGISTRY.get_sample_value("snip_rate_limited_total", {"reason": reason}) or 0.0


def requests_count(path: str, status: int) -> float:
    labels = {"method": "GET", "path": path, "status": str(status)}
    return REGISTRY.get_sample_value("snip_http_requests_total", labels) or 0.0


# --- GET /{code} 초당 한도 ---------------------------------------------


def test_redirect_over_burst_gets_429_html(client, clock, link):
    before = limited_count("rate")
    statuses = [get(client, "/sogang").status_code for _ in range(20)]
    assert statuses == [302] * 20  # 버스트 20 까지는 통과

    res = get(client, "/sogang")

    assert res.status_code == 429
    assert res.headers["content-type"].startswith("text/html")
    assert "요청이 너무 많습니다" in res.text
    assert res.headers["Retry-After"] == "1"
    assert res.headers["Cache-Control"] == "no-store"
    assert limited_count("rate") == before + 1


def test_redirect_tokens_refill_over_time(client, clock, link):
    for _ in range(20):
        get(client, "/sogang")
    assert get(client, "/sogang").status_code == 429

    clock.advance(0.1)  # 초당 10건 → 0.1초에 1건
    assert get(client, "/sogang").status_code == 302
    assert get(client, "/sogang").status_code == 429


def test_429_is_counted_under_route_template(client, clock, link):
    before = requests_count("/{code}", 429)
    for _ in range(21):
        get(client, "/sogang")

    assert requests_count("/{code}", 429) == before + 1


# --- /api/* 초당 한도 --------------------------------------------------


def test_api_over_burst_gets_429_error_format(client, clock):
    for _ in range(40):
        assert get(client, "/api/links").status_code != 429

    res = get(client, "/api/links")

    assert res.status_code == 429
    assert res.json() == {
        "error": {
            "code": "RATE_LIMITED",
            "message": "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요.",
            "field": None,
        }
    }
    assert res.headers["Retry-After"] == "1"


def test_api_429_keeps_cors_headers(client, clock):
    origin = "http://localhost:3000"
    for _ in range(40):
        get(client, "/api/links", Origin=origin)

    res = get(client, "/api/links", Origin=origin)

    assert res.status_code == 429
    assert res.headers["access-control-allow-origin"] == origin


def test_redirect_and_api_limits_are_separate(client, clock, link):
    for _ in range(20):
        get(client, "/sogang")
    assert get(client, "/sogang").status_code == 429

    assert get(client, "/api/links").status_code != 429


# --- 404 연속 → 차단 · 해제 ------------------------------------------


def _scan(client, clock, count: int, interval: float = 0.2) -> list[int]:
    """없는 코드를 interval 초 간격으로 count 번 요청한다 (초당 한도에는 걸리지 않게)."""
    statuses = []
    for i in range(count):
        statuses.append(get(client, f"/zz{i:03d}").status_code)
        clock.advance(interval)
    return statuses


def test_repeated_404_blocks_ip_then_releases(client, clock, link):
    before = limited_count("scan_block")
    assert _scan(client, clock, 20) == [404] * 20

    # 차단 중에는 있는 링크도 열 수 없다
    res = get(client, "/sogang")
    assert res.status_code == 429
    assert "요청이 너무 많습니다" in res.text
    assert 590 <= int(res.headers["Retry-After"]) <= 600
    assert limited_count("scan_block") == before + 1

    clock.advance(600)
    assert get(client, "/sogang").status_code == 302


def test_404_outside_window_does_not_block(client, clock, link):
    # 19번 → 1분 넘게 쉼 → 19번: 1분 안에는 20번이 되지 않는다
    assert _scan(client, clock, 19) == [404] * 19
    clock.advance(61)
    assert _scan(client, clock, 19) == [404] * 19

    assert get(client, "/sogang").status_code == 302


def test_scan_block_does_not_cover_api(client, clock):
    _scan(client, clock, 20)
    assert get(client, "/zz999").status_code == 429

    assert get(client, "/api/links").status_code != 429


# --- 예외 경로 · 꺼짐 --------------------------------------------------


@pytest.mark.parametrize("path", ["/healthz", "/metrics"])
def test_exempt_paths_are_not_limited(client, clock, path):
    statuses = {get(client, path).status_code for _ in range(60)}
    assert 429 not in statuses


def test_disabled_by_default(client, link):
    assert rate_limiter.enabled is False
    statuses = {get(client, "/sogang").status_code for _ in range(30)}
    assert statuses == {302}


# --- 클라이언트 IP: 신뢰 프록시일 때만 X-Forwarded-For ------------------
# 운영에서는 uvicorn 이 FORWARDED_ALLOW_IPS 로 이 미들웨어를 앱 앞에 둔다.
# TestClient 의 접속 주소는 "testclient" 이다.


def _behind_proxy(trusted_hosts: str) -> TestClient:
    return TestClient(ProxyHeadersMiddleware(app, trusted_hosts=trusted_hosts))


def test_trusted_proxy_separates_clients_by_forwarded_for(client, clock, link):
    proxied = _behind_proxy("testclient")
    for _ in range(20):
        get(proxied, "/sogang", **{"X-Forwarded-For": "203.0.113.10"})
    assert get(proxied, "/sogang", **{"X-Forwarded-For": "203.0.113.10"}).status_code == 429

    # 같은 프록시 뒤의 다른 사용자는 막히지 않는다
    assert get(proxied, "/sogang", **{"X-Forwarded-For": "198.51.100.7"}).status_code == 302


def test_forwarded_for_uses_last_untrusted_hop(client, clock, link):
    proxied = _behind_proxy("testclient,10.0.0.0/8")
    # 클라이언트가 위조한 앞쪽 값은 무시하고, 신뢰 프록시(10.x)가 붙인 IP 를 쓴다
    for i in range(20):
        get(proxied, "/sogang", **{"X-Forwarded-For": f"1.1.1.{i}, 203.0.113.10, 10.0.0.5"})

    res = get(proxied, "/sogang", **{"X-Forwarded-For": "9.9.9.9, 203.0.113.10, 10.0.0.5"})
    assert res.status_code == 429


def test_untrusted_peer_forwarded_for_is_ignored(client, clock, link):
    proxied = _behind_proxy("10.0.0.1")  # 접속한 쪽(testclient)은 신뢰 프록시가 아니다
    for i in range(20):
        get(proxied, "/sogang", **{"X-Forwarded-For": f"203.0.113.{i}"})

    # 헤더를 바꿔도 같은 IP(testclient)로 묶인다
    assert get(proxied, "/sogang", **{"X-Forwarded-For": "198.51.100.7"}).status_code == 429


# --- 메모리 정리 -------------------------------------------------------


def test_idle_state_is_swept(client, clock, link):
    get(client, "/sogang")
    _scan(client, clock, 3)
    assert rate_limiter._buckets and rate_limiter._scans

    clock.advance(120)
    get(client, "/healthz")  # 예외 경로는 정리를 일으키지 않는다
    get(client, "/api/links")  # 이 요청이 정리를 일으키고 자기 버킷만 남긴다

    assert list(rate_limiter._buckets) == [("api", "testclient")]
    assert rate_limiter._scans == {}
