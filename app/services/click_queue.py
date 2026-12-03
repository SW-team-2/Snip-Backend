"""클릭 Write-behind 의 API 쪽: 클릭을 Redis Stream 에 넣는다. 저장은 click-writer 가 한다.

  리다이렉트 ─XADD─▶ snip:clicks ─XREADGROUP─▶ click-writer ─묶어서 INSERT─▶ DB ─▶ XACK · XDEL
                                                 (app/workers/click_writer.py)

켜기: Redis 설정(app/core/redis.py) + CLICK_WRITE_MODE=stream. 아니면 지금처럼 DB 에 바로 저장한다.
넣지 못하면(Redis 장애 · 메모리 부족) False 를 돌려주고, 호출한 쪽이 DB 에 바로 저장한다.
"""

import json
import logging
from datetime import datetime
from typing import Annotated

from fastapi import Depends

from app.core.config import get_settings
from app.core.metrics import CLICK_QUEUE
from app.core.redis import Backoff, make_redis, redis_enabled

log = logging.getLogger("snip.click_queue")

STREAM = "snip:clicks"
GROUP = "click-writers"
FIELD = "c"  # 이벤트 하나 = 필드 하나(JSON)
RETRY_AFTER_SECONDS = 10.0


def encode(row: dict) -> str:
    return json.dumps(
        {**row, "clicked_at": row["clicked_at"].isoformat()},
        ensure_ascii=False,
        separators=(",", ":"),
    )


def decode(raw: str | bytes, event_id: str) -> dict:
    """Stream 항목 → clicks 행. 형식이 틀리면 ValueError/KeyError/TypeError."""
    data = json.loads(raw)
    return {
        "url_id": int(data["url_id"]),
        "clicked_at": datetime.fromisoformat(data["clicked_at"]),
        "referrer": data.get("referrer"),
        "referrer_app": data.get("referrer_app"),
        "device": data.get("device"),
        "browser": data.get("browser"),
        "visitor_hash": data.get("visitor_hash"),
        "event_id": event_id,
    }


class ClickQueue:
    def __init__(self, client, clock=None):
        self.client = client
        if clock is None:
            self.backoff = Backoff(RETRY_AFTER_SECONDS)
        else:
            self.backoff = Backoff(RETRY_AFTER_SECONDS, clock)

    def enqueue(self, row: dict) -> bool:
        if self.backoff.active():
            CLICK_QUEUE.labels("fallback").inc()
            return False
        try:
            self.client.xadd(STREAM, {FIELD: encode(row)})
        except Exception as exc:
            CLICK_QUEUE.labels("fallback").inc()
            if self.backoff.trip():
                log.warning(
                    "click queue unavailable, writing clicks to DB directly for %.0fs: %s: %s",
                    RETRY_AFTER_SECONDS,
                    type(exc).__name__,
                    exc,
                )
            return False
        CLICK_QUEUE.labels("queued").inc()
        return True


_queue: ClickQueue | None = None
_queue_ready = False


def get_click_queue() -> ClickQueue | None:
    global _queue, _queue_ready
    if not _queue_ready:
        settings = get_settings()
        if settings.click_write_mode == "stream" and redis_enabled(settings):
            _queue = ClickQueue(make_redis(settings))
        _queue_ready = True
    return _queue


ClickQueueDep = Annotated[ClickQueue | None, Depends(get_click_queue)]
