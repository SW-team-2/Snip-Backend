"""click-writer: Redis Stream 의 클릭을 묶어서 DB 에 저장한다 (Write-behind 의 저장 쪽).

    python -m app.workers.click_writer

  1. 소비자 그룹 click-writers 로 새 이벤트를 최대 BATCH_SIZE 건, 최대 BLOCK_MS 기다려 읽는다.
  2. 한 번의 INSERT(여러 행) + 커밋. event_id 가 이미 있으면 건너뛴다.
  3. 커밋한 뒤에 XACK · XDEL. 커밋 전에 죽으면 이벤트가 pending 으로 남는다.
  4. 저장에 실패하면(DB 장애) 다음 차례에 자기 pending 부터 바로 다시 저장한다.
     그 재시도마저 실패하면 RETRY_OWN_SECONDS 동안은 새 이벤트를 처리한다
     (계속 실패하는 이벤트 하나가 큐 전체를 막지 않게).
     죽은 writer 가 남긴 pending 은 CLAIM_IDLE_MS 가 지난 뒤 살아 있는 writer 가 가져가
     다시 처리한다 (XAUTOCLAIM).
     → 최소 1회 저장. 중복은 event_id UNIQUE 가 막는다.
  5. 없는 링크를 가리키는 클릭(외래키 오류)은 그것만 버리고 나머지를 저장한다.
     앱은 링크를 지우지 않지만(삭제 표시만 함) 부하 테스트 seed.sql · 백업 복원은 링크 행을 지운다.
     이때 캐시에 남은 옛 링크 id 로 들어온 클릭 하나가 묶음 전체를 계속 실패시켜
     큐가 멈추지 않게 한다.

Pod 여러 개가 같은 그룹으로 나눠 읽는다. 소비자 이름은 Pod 이름(HOSTNAME).
지표는 METRICS_PORT 의 /metrics (Prometheus job snip-click-writer).
"""

import logging
import os
import signal
import time

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram, start_http_server
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import get_settings
from app.core.logging import setup_logging
from app.models import Url
from app.services.click_queue import FIELD, GROUP, STREAM, decode
from app.services.clicks import insert_clicks

log = logging.getLogger("snip.click_writer")

BATCH_SIZE = 500
BLOCK_MS = 1000
CLAIM_IDLE_MS = 60_000
CLAIM_EVERY_SECONDS = 30
# 자기 pending 재시도가 실패한 뒤 다음 재시도까지.
# DB 가 돌아온 뒤 저장이 늦어지는 최대 시간이기도 하다.
RETRY_OWN_SECONDS = 5
STATS_EVERY_SECONDS = 15
METRICS_PORT = 9100
# 블로킹 읽기(BLOCK_MS)보다 길어야 한다.
REDIS_TIMEOUT_SECONDS = 5

REGISTRY = CollectorRegistry()
WRITTEN = Counter(
    "snip_click_writer_events_total",
    "click-writer 가 처리한 이벤트 수 "
    "(saved: 저장, invalid: 형식 오류로 버림, orphan: 없는 링크라 버림)",
    ["result"],
    registry=REGISTRY,
)
BATCH_FAILURES = Counter(
    "snip_click_writer_batch_failures_total",
    "DB 저장에 실패한 묶음 수 (이벤트는 pending 으로 남아 다시 처리된다)",
    registry=REGISTRY,
)
BATCH_SECONDS = Histogram(
    "snip_click_writer_batch_seconds",
    "묶음 하나를 DB 에 저장하는 시간(초)",
    registry=REGISTRY,
)
STREAM_LENGTH = Gauge(
    "snip_click_stream_length",
    "Stream 에 남은 이벤트 수 (저장 대기 + 처리 중)",
    registry=REGISTRY,
)
STREAM_PENDING = Gauge(
    "snip_click_stream_pending",
    "읽었지만 아직 ACK 하지 않은 이벤트 수",
    registry=REGISTRY,
)


def ensure_group(client) -> None:
    """그룹이 없으면 만든다. id 0: 그룹이 생기기 전에 쌓인 이벤트도 처리한다."""
    try:
        client.xgroup_create(STREAM, GROUP, id="0", mkstream=True)
    except Exception as exc:
        if "BUSYGROUP" not in str(exc):
            raise


def _text(value) -> str:
    return value.decode() if isinstance(value, bytes) else value


def process(client, session_factory, entries) -> int:
    """(id, {field: value}) 목록을 저장하고 ACK 한다. 저장한 건수를 돌려준다.

    DB 저장이 실패하면 예외를 그대로 올린다 (ACK 하지 않으므로 나중에 다시 처리된다).
    """
    rows, ids, invalid = [], [], []
    for raw_id, fields in entries:
        event_id = _text(raw_id)
        try:
            raw = fields.get(FIELD) if FIELD in fields else fields.get(FIELD.encode())
            rows.append(decode(raw, event_id))
            ids.append(event_id)
        except (ValueError, KeyError, TypeError):
            # 고칠 수 없는 이벤트는 다시 시도해도 같다. 기록만 남기고 버린다.
            log.error("invalid click event dropped: id=%s fields=%r", event_id, fields)
            invalid.append(event_id)

    if rows:
        started = time.perf_counter()
        try:
            _save(session_factory, rows)
        except IntegrityError:
            rows, orphans = _drop_orphans(session_factory, rows)
            if not orphans:
                raise  # 링크 문제가 아니다. pending 으로 남겨 다시 시도한다
            log.warning("clicks for missing links dropped: count=%d", orphans)
            WRITTEN.labels("orphan").inc(orphans)
            _save(session_factory, rows)
        BATCH_SECONDS.observe(time.perf_counter() - started)
        WRITTEN.labels("saved").inc(len(rows))
    if invalid:
        WRITTEN.labels("invalid").inc(len(invalid))

    done = ids + invalid
    if done:
        # 처리한 이벤트는 지운다. 남겨 두면 Stream 이 계속 자라 메모리를 차지한다.
        pipe = client.pipeline(transaction=False)
        pipe.xack(STREAM, GROUP, *done)
        pipe.xdel(STREAM, *done)
        pipe.execute()
    return len(rows)


def _save(session_factory, rows) -> None:
    if not rows:
        return
    with session_factory() as db:
        insert_clicks(db, rows)
        db.commit()


def _drop_orphans(session_factory, rows) -> tuple[list[dict], int]:
    """링크가 있는 행만 남긴다. (남은 행, 버린 수)"""
    with session_factory() as db:
        existing = set(db.scalars(select(Url.id).where(Url.id.in_({r["url_id"] for r in rows}))))
    kept = [r for r in rows if r["url_id"] in existing]
    return kept, len(rows) - len(kept)


def update_stats(client) -> None:
    STREAM_LENGTH.set(client.xlen(STREAM))
    STREAM_PENDING.set(client.xpending(STREAM, GROUP)["pending"])


class Writer:
    def __init__(self, client, session_factory, consumer: str, clock=time.monotonic):
        self.client = client
        self.session_factory = session_factory
        self.consumer = consumer
        self.clock = clock
        self.stopping = False
        self._next_claim = 0.0
        self._next_stats = 0.0
        # 자기 pending 을 먼저 다시 처리할지. 저장에 실패하면 켜진 채로 남는다.
        # 시작할 때도 켠다: 같은 이름으로 다시 뜬 writer 가 전에 들고 있던 것을 바로 처리한다.
        self._retry_own = True
        self._next_own_retry = 0.0

    def step(self) -> None:
        """한 번 읽고 저장한다. 예외는 run() 이 받아 잠시 쉬었다 다시 한다."""
        now = self.clock()
        if now >= self._next_claim:
            self._next_claim = now + CLAIM_EVERY_SECONDS
            # 죽은 writer 가 들고 있던 이벤트를 가져온다.
            _, claimed, *_ = self.client.xautoclaim(
                STREAM, GROUP, self.consumer, CLAIM_IDLE_MS, start_id="0-0", count=BATCH_SIZE
            )
            if claimed:
                log.info("reclaimed %d pending click events", len(claimed))
                self._retry_own = True  # 가져온 것은 이제 내 pending 이다
                process(self.client, self.session_factory, claimed)
        if now >= self._next_stats:
            self._next_stats = now + STATS_EVERY_SECONDS
            update_stats(self.client)

        if self._retry_own and now >= self._next_own_retry:
            try:
                if self._process_own_pending():
                    return  # 남은 pending 은 다음 차례에 (새 이벤트는 그 뒤에 읽는다)
            except Exception:
                # 계속 실패하는 이벤트(DB 장애가 아닌 데이터 문제)가 있어도 새 이벤트는 처리되게
                # 한동안 재시도를 쉰다. 그동안 새 이벤트가 실패하면 그것도 pending 으로 남는다.
                self._next_own_retry = now + RETRY_OWN_SECONDS
                raise

        resp = self.client.xreadgroup(
            GROUP, self.consumer, {STREAM: ">"}, count=BATCH_SIZE, block=BLOCK_MS
        )
        for _stream, entries in resp or []:
            # 저장에 실패하면 다음 차례에 자기 pending 으로 다시 처리한다.
            # 성공해도 끄지 않는다: 앞서 실패한 pending 이 남아 있을 수 있다
            # (없으면 다음 확인 때 꺼진다).
            self._retry_own = True
            process(self.client, self.session_factory, entries)

    def _process_own_pending(self) -> bool:
        """이 writer 가 읽고 아직 ACK 하지 않은 이벤트를 다시 저장한다. 처리할 것이 있었으면 True.

        DB 장애로 저장에 실패한 묶음을 CLAIM_IDLE_MS(60초)까지 기다리지 않고 DB 가 돌아오는 대로
        저장하기 위해서다. 실패하면 예외가 run() 으로 올라가고 1초 뒤 다시 시도한다.
        """
        resp = self.client.xreadgroup(GROUP, self.consumer, {STREAM: "0"}, count=BATCH_SIZE)
        entries = [entry for _stream, items in resp or [] for entry in items]
        # pending 인데 Stream 에서 지워진 이벤트는 내용이 없다. 저장할 것이 없으니 ACK 만 한다.
        gone = [entry_id for entry_id, fields in entries if not fields]
        if gone:
            self.client.xack(STREAM, GROUP, *gone)
        live = [(entry_id, fields) for entry_id, fields in entries if fields]
        if not live:
            self._retry_own = False
            return False
        log.info("retrying %d pending click events", len(live))
        process(self.client, self.session_factory, live)
        return True

    def run(self) -> None:
        ensure_group(self.client)
        log.info("click writer started: consumer=%s stream=%s", self.consumer, STREAM)
        failing = False
        while not self.stopping:
            try:
                self.step()
                if failing:
                    log.info("click writer recovered")
                    failing = False
            except Exception:
                BATCH_FAILURES.inc()
                if not failing:
                    log.exception("click writer step failed, retrying")
                    failing = True
                time.sleep(1)
        log.info("click writer stopped")


def main() -> None:
    settings = get_settings()
    setup_logging(settings.log_format, settings.log_level)

    from app.core.db import SessionLocal
    from app.core.redis import make_redis

    client = make_redis(settings, timeout=REDIS_TIMEOUT_SECONDS)
    if client is None:
        raise SystemExit("Redis 설정(REDIS_SENTINELS 또는 REDIS_URL)이 없습니다.")
    start_http_server(METRICS_PORT, registry=REGISTRY)
    writer = Writer(client, SessionLocal, consumer=os.environ.get("HOSTNAME", "click-writer"))

    def stop(*_):
        # 지금 묶음까지 마치고 끝낸다 (최대 BLOCK_MS 기다림).
        writer.stopping = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    writer.run()


if __name__ == "__main__":
    main()
