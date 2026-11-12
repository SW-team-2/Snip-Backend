"""동시에 처리하는 요청 수를 DB 연결 수 이하로 제한하는 미들웨어."""

import anyio
from starlette.types import ASGIApp, Receive, Scope, Send


class ConcurrencyLimitMiddleware:
    """처리 중인 요청이 limit 개를 넘으면 나머지는 입구에서 차례를 기다리게 한다.

    동기(def) 의존성과 엔드포인트는 각각 따로 스레드 풀(기본 40개)에서 실행된다.
    제한이 없으면 요청이 몰릴 때 'DB 연결을 쥔 채 스레드를 기다리는 요청'과
    '스레드를 쥔 채 DB 연결을 기다리는 요청'이 서로를 막아, 연결 대기 시간(30초)이
    끝날 때까지 거의 모든 요청이 멈춘다. 처리 중인 요청을 DB 연결 수 이하로 두면
    연결을 기다리는 일이 없어 이 교착이 생기지 않는다.
    입구에서 기다리는 요청은 스레드도 DB 연결도 쥐지 않는다.
    """

    def __init__(self, app: ASGIApp, limit: int, exempt_paths: frozenset[str] = frozenset()):
        self.app = app
        self.limit = limit
        self.exempt_paths = exempt_paths
        # 이벤트 루프가 뜬 뒤에 만든다 (anyio 동기화 객체는 실행 중인 루프에 묶인다)
        self._semaphore: anyio.Semaphore | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in self.exempt_paths:
            await self.app(scope, receive, send)
            return
        if self._semaphore is None:
            self._semaphore = anyio.Semaphore(self.limit)
        async with self._semaphore:
            await self.app(scope, receive, send)
