import anyio

from app.core.concurrency import ConcurrencyLimitMiddleware


class SlowApp:
    """요청마다 잠깐 머무르며 동시에 처리 중인 요청 수의 최댓값을 기록하는 ASGI 앱."""

    def __init__(self):
        self.active = 0
        self.max_active = 0
        self.done = 0

    async def __call__(self, scope, receive, send):
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        await anyio.sleep(0.01)
        self.active -= 1
        self.done += 1


async def _noop_receive():
    return {"type": "http.request"}


async def _noop_send(message):
    pass


def _run_concurrently(middleware, path: str, count: int, scope_type: str = "http") -> None:
    async def main():
        async with anyio.create_task_group() as tg:
            for _ in range(count):
                scope = {"type": scope_type, "path": path}
                tg.start_soon(middleware, scope, _noop_receive, _noop_send)

    anyio.run(main)


def test_limits_concurrent_requests():
    inner = SlowApp()
    middleware = ConcurrencyLimitMiddleware(inner, limit=3)

    _run_concurrently(middleware, "/api/links", count=20)

    assert inner.max_active == 3
    # 제한을 넘은 요청은 거절되지 않고 차례를 기다렸다가 모두 처리된다
    assert inner.done == 20


def test_exempt_paths_are_not_limited():
    inner = SlowApp()
    middleware = ConcurrencyLimitMiddleware(inner, limit=3, exempt_paths=frozenset({"/metrics"}))

    _run_concurrently(middleware, "/metrics", count=20)

    assert inner.max_active == 20


def test_non_http_scopes_are_not_limited():
    inner = SlowApp()
    middleware = ConcurrencyLimitMiddleware(inner, limit=3)

    _run_concurrently(middleware, "", count=20, scope_type="lifespan")

    assert inner.max_active == 20
