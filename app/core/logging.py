"""JSON 한 줄 로그와 요청 ID.

로그는 컨테이너 stdout 으로 나가고 Alloy 가 Loki 로 보낸다(ops/monitoring).
한 줄이 JSON 객체 하나라서 Loki 에서 `| json | status >= 500` 처럼 필드로 거를 수 있다.
"""

import json
import logging
import re
import sys
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from time import perf_counter

from opentelemetry import trace
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_ID_HEADER = "X-Request-Id"

# 요청 처리 중에 남기는 모든 로그에 붙는다. 스레드 풀(동기 엔드포인트)과
# 백그라운드 작업(클릭 저장)에도 컨텍스트가 복사되므로 같은 ID 가 이어진다.
request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

# 밖에서 받은 X-Request-Id 는 이 형식일 때만 이어 쓴다. 로그에 임의 문자열이 섞이는 것을 막는다.
_VALID_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")

# 접근 로그를 남기지 않는 경로. /metrics 는 15초마다 수집되어 로그만 부풀린다.
_ACCESS_LOG_EXCLUDED = frozenset({"/metrics"})

# LogRecord 기본 속성. 이 밖의 속성(logger.info(..., extra={...}))만 JSON 필드로 옮긴다.
# color_message 는 uvicorn 이 터미널 색상 코드를 넣어 보내는 값이라 뺀다.
_RESERVED_ATTRS = frozenset(vars(logging.makeLogRecord({}))) | {
    "message",
    "asctime",
    "request_id",
    "trace_id",
    "span_id",
    "color_message",
}

access_logger = logging.getLogger("snip.access")

_base_record_factory = logging.getLogRecordFactory()


def _record_factory(*args, **kwargs) -> logging.LogRecord:
    """로그를 남기는 순간의 요청 ID 를 레코드에 새긴다.

    포맷은 핸들러가 나중에 할 수도 있으므로 그때의 컨텍스트에 기대지 않는다.
    """
    record = _base_record_factory(*args, **kwargs)
    record.request_id = request_id_var.get()
    # 트레이스가 켜져 있고(app/core/tracing.py) 요청 처리 중이면 그 요청의 trace_id.
    # Grafana 에서 로그 줄 → Tempo 트레이스로 바로 넘어가는 데 쓴다. 꺼져 있으면 붙지 않는다.
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        record.trace_id = format(ctx.trace_id, "032x")
        record.span_id = format(ctx.span_id, "016x")
    return record


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        request_id = getattr(record, "request_id", None) or request_id_var.get()
        if request_id:
            entry["request_id"] = request_id
        trace_id = getattr(record, "trace_id", None)
        if trace_id:
            entry["trace_id"] = trace_id
            entry["span_id"] = record.span_id
        for key, value in vars(record).items():
            if key not in _RESERVED_ATTRS and not key.startswith("_"):
                entry[key] = value
        if record.exc_info and record.exc_info[0] is not None:
            entry["exc_type"] = record.exc_info[0].__name__
            entry["exc_message"] = str(record.exc_info[1])
            entry["stacktrace"] = self.formatException(record.exc_info)
        return json.dumps(entry, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    """로컬 개발용. 사람이 읽기 쉬운 한 줄 형식."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)-7s %(name)s [%(request_id)s] %(message)s")

    def format(self, record: logging.LogRecord) -> str:
        record.request_id = getattr(record, "request_id", None) or request_id_var.get() or "-"
        return super().format(record)


def setup_logging(fmt: str = "json", level: str = "INFO") -> None:
    """루트 로거에 stdout 핸들러 하나만 둔다. 여러 번 불러도 결과가 같다.

    uvicorn 은 앱을 import 하기 전에 자기 로거를 설정하므로, 여기서 uvicorn 로거의 핸들러를
    떼어 루트로 보내 같은 형식으로 찍히게 한다. uvicorn 의 접근 로그는 요청 ID·라우트가 없으므로
    끄고 RequestContextMiddleware 가 대신 남긴다.
    """
    logging.setLogRecordFactory(_record_factory)

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(level.upper())

    for name in ("uvicorn", "uvicorn.error"):
        uv = logging.getLogger(name)
        uv.handlers = []
        uv.propagate = True
    uvicorn_access = logging.getLogger("uvicorn.access")
    uvicorn_access.handlers = []
    uvicorn_access.propagate = False
    uvicorn_access.disabled = True


def _incoming_request_id(scope: Scope) -> str | None:
    for name, value in scope.get("headers", []):
        if name == b"x-request-id":
            candidate = value.decode("latin-1")
            return candidate if _VALID_REQUEST_ID.match(candidate) else None
    return None


class RequestContextMiddleware:
    """요청 ID 를 정하고, 응답 헤더로 돌려주고, 요청이 끝나면 접근 로그를 한 줄 남긴다.

    가장 바깥에 두어야 다른 미들웨어·백그라운드 작업의 로그에도 요청 ID 가 붙는다.
    클라이언트 IP 는 남기지 않는다 (방문자 IP 를 저장하지 않는다는 원칙, README 참고).
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = _incoming_request_id(scope) or uuid.uuid4().hex
        token = request_id_var.set(request_id)
        # Tempo 에서 요청 ID 로도 트레이스를 찾게 한다 (트레이스가 꺼져 있으면 아무 일도 안 함).
        trace.get_current_span().set_attribute("snip.request_id", request_id)
        started = perf_counter()
        finished: float | None = None
        status = 500  # 응답을 시작하기 전에 예외가 나면 그대로 500 으로 기록한다

        async def send_with_request_id(message: Message) -> None:
            nonlocal status, finished
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message).append(REQUEST_ID_HEADER, request_id)
            elif message["type"] == "http.response.body" and not message.get("more_body"):
                # 응답을 다 보낸 시점. 이후 백그라운드 작업(클릭 저장) 시간은 빼고 잰다.
                finished = perf_counter()
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        finally:
            if scope["path"] not in _ACCESS_LOG_EXCLUDED:
                route = scope.get("route")
                access_logger.info(
                    "%s %s %s",
                    scope["method"],
                    scope["path"],
                    status,
                    extra={
                        "method": scope["method"],
                        "path": scope["path"],
                        # 메트릭과 같은 라우트 템플릿. 단축 코드별로 갈라지지 않아 묶어 보기 좋다.
                        "route": getattr(route, "path", "__unmatched__"),
                        "status": status,
                        "duration_ms": round(((finished or perf_counter()) - started) * 1000, 1),
                    },
                )
            request_id_var.reset(token)
