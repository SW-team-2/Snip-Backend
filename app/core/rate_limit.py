"""IP 별 요청 제한 미들웨어 (#75). 단축 코드 무작위 대입과 요청 폭주를 막는다.

- GET /{code}: IP 당 초당 redirect_rate 건 (버스트 redirect_burst)
- /api/*:     IP 당 초당 api_rate 건 (버스트 api_burst)
- /{code} 404 가 scan_window 초 안에 scan_404_limit 번 나오면
  그 IP 의 /{code} 를 scan_block 초 동안 막는다

IP 는 request.client.host 를 쓴다. 프록시 뒤에서는 uvicorn 이 FORWARDED_ALLOW_IPS 에 등록된
프록시에서 온 요청일 때만 X-Forwarded-For 의 마지막 비신뢰 IP 로 바꿔 준다.
그 설정이 없으면 모든 방문자가 프록시 IP 하나로 보여 정상 사용자까지 함께 막히므로,
요청 제한은 기본으로 꺼 두고(RATE_LIMIT_ENABLED) 클라이언트 IP 를 확인한 환경에서만 켠다.

상태는 앱 메모리에 둔다. snip-api 는 Pod 1개 · 프로세스 1개라 충분하다.
Pod 를 늘리면 공유 저장소가 필요하다.
이벤트 루프 한 곳에서만 읽고 쓰므로(await 없이 판단·갱신) 잠금이 필요 없다.
"""

import logging
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field

from fastapi.responses import HTMLResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.api.redirect import page
from app.core.exceptions import error_response
from app.core.metrics import RATE_LIMITED
from app.schemas.link import RESERVED_CODES

logger = logging.getLogger(__name__)

REDIRECT = "redirect"
API = "api"

REASON_RATE = "rate"
REASON_SCAN_BLOCK = "scan_block"

_REDIRECT_ROUTE = "/{code}"
_API_PREFIX = "/api/"
_API_MESSAGE = "요청이 너무 많습니다. 잠시 후 다시 시도해 주세요."
# 오래 안 쓴 IP 상태를 지우는 간격(초). IP 마다 상태가 쌓여 메모리가 늘지 않게 한다.
_SWEEP_INTERVAL = 60.0


@dataclass
class _Bucket:
    tokens: float
    updated: float


@dataclass
class _ScanState:
    misses: deque[float] = field(default_factory=deque)
    blocked_until: float = 0.0


class RateLimiter:
    """IP · 분류(redirect / api)별 토큰 버킷과 /{code} 404 차단 상태."""

    def __init__(
        self,
        *,
        enabled: bool = True,
        redirect_rate: float = 10,
        redirect_burst: int = 20,
        api_rate: float = 20,
        api_burst: int = 40,
        scan_404_limit: int = 20,
        scan_window: float = 60,
        scan_block: float = 600,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.enabled = enabled
        self.limits = {REDIRECT: (redirect_rate, redirect_burst), API: (api_rate, api_burst)}
        self.scan_404_limit = scan_404_limit
        self.scan_window = scan_window
        self.scan_block = scan_block
        self.clock = clock
        self.reset()

    def reset(self) -> None:
        self._buckets: dict[tuple[str, str], _Bucket] = {}
        self._scans: dict[str, _ScanState] = {}
        self._next_sweep = self.clock() + _SWEEP_INTERVAL

    def check(self, kind: str, ip: str) -> tuple[str, int] | None:
        """허용이면 None, 막으면 (사유, Retry-After 초)."""
        now = self.clock()
        self._maybe_sweep(now)

        if kind == REDIRECT:
            scan = self._scans.get(ip)
            if scan is not None and scan.blocked_until > now:
                return REASON_SCAN_BLOCK, math.ceil(scan.blocked_until - now)

        rate, burst = self.limits[kind]
        bucket = self._buckets.get((kind, ip))
        if bucket is None:
            bucket = self._buckets[(kind, ip)] = _Bucket(tokens=burst, updated=now)
        else:
            bucket.tokens = min(burst, bucket.tokens + (now - bucket.updated) * rate)
            bucket.updated = now
        if bucket.tokens >= 1:
            bucket.tokens -= 1
            return None
        return REASON_RATE, max(1, math.ceil((1 - bucket.tokens) / rate))

    def record_404(self, ip: str) -> None:
        now = self.clock()
        scan = self._scans.setdefault(ip, _ScanState())
        misses = scan.misses
        misses.append(now)
        while misses and misses[0] <= now - self.scan_window:
            misses.popleft()
        if len(misses) >= self.scan_404_limit:
            scan.blocked_until = now + self.scan_block
            misses.clear()
            # IP 는 남기지 않는다 (클릭 기록도 IP 를 해시로만 저장한다)
            logger.warning(
                "단축 코드 대입 의심: 한 IP 에서 %d초 안에 없는 코드 %d번 → %d초 차단",
                self.scan_window,
                self.scan_404_limit,
                self.scan_block,
            )

    def _maybe_sweep(self, now: float) -> None:
        if now < self._next_sweep:
            return
        self._next_sweep = now + _SWEEP_INTERVAL
        for key, bucket in list(self._buckets.items()):
            rate, burst = self.limits[key[0]]
            # 지금쯤 버킷이 가득 찼다면 처음 보는 IP 와 같으므로 지워도 된다
            if bucket.tokens + (now - bucket.updated) * rate >= burst:
                del self._buckets[key]
        for ip, scan in list(self._scans.items()):
            recent = scan.misses and scan.misses[-1] > now - self.scan_window
            if scan.blocked_until <= now and not recent:
                del self._scans[ip]


def rate_limited_page(retry_after: int) -> HTMLResponse:
    """/{code} 의 429 안내 페이지. 404 · 410 과 같은 형식."""
    response = page(429, "요청이 너무 많습니다", "잠시 후 다시 시도해 주세요.")
    response.headers["Retry-After"] = str(retry_after)
    return response


@dataclass(frozen=True)
class _RouteLabel:
    """라우터를 거치지 않고 429 로 응답할 때 접근 로그 · 요청 메트릭에 남길 경로 (라우트 템플릿)."""

    path: str


_REDIRECT_LABEL = _RouteLabel(_REDIRECT_ROUTE)
_API_LABEL = _RouteLabel("/api/*")
# 한 단계 경로 중 /{code} 가 아닌 것 (app/schemas/link.py 의 RESERVED_CODES 와 FastAPI 문서 경로)
_NOT_REDIRECT = RESERVED_CODES | {"openapi.json"}


def _kind_of(path: str) -> str | None:
    """경로 모양으로 분류한다. 라우터가 고를 라우트를 미들웨어에서 미리 알 수 없다."""
    if path.startswith(_API_PREFIX):
        return API
    segment = path[1:]
    if segment and "/" not in segment and segment not in _NOT_REDIRECT:
        return REDIRECT
    return None


class RateLimitMiddleware:
    def __init__(
        self, app: ASGIApp, limiter: RateLimiter, exempt_paths: frozenset[str] = frozenset()
    ):
        self.app = app
        self.limiter = limiter
        self.exempt_paths = exempt_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if (
            scope["type"] != "http"
            or not self.limiter.enabled
            or scope["path"] in self.exempt_paths
        ):
            await self.app(scope, receive, send)
            return

        kind = _kind_of(scope["path"])
        if kind is None:
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        ip = client[0] if client else "unknown"
        blocked = self.limiter.check(kind, ip)
        if blocked is not None:
            reason, retry_after = blocked
            RATE_LIMITED.labels(reason).inc()
            if kind == REDIRECT:
                scope["route"] = _REDIRECT_LABEL
                response = rate_limited_page(retry_after)
            else:
                scope["route"] = _API_LABEL
                response = error_response(429, "RATE_LIMITED", _API_MESSAGE)
                response.headers["Retry-After"] = str(retry_after)
            await response(scope, receive, send)
            return

        if kind != REDIRECT:
            await self.app(scope, receive, send)
            return

        async def send_and_count_404(message: Message) -> None:
            if message["type"] == "http.response.start" and message["status"] == 404:
                self.limiter.record_404(ip)
            await send(message)

        await self.app(scope, receive, send_and_count_404)
