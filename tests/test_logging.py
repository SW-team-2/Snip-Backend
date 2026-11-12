import json
import logging
import sys

import pytest

from app.core.logging import (
    REQUEST_ID_HEADER,
    JsonFormatter,
    TextFormatter,
    request_id_var,
    setup_logging,
)


def _record(msg="hello", **extra) -> logging.LogRecord:
    record = logging.makeLogRecord({"name": "snip.test", "levelname": "INFO", "msg": msg})
    record.__dict__.update(extra)
    return record


def _access_logs(caplog) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.name == "snip.access"]


# ── JsonFormatter ─────────────────────────────────────────────


def test_json_formatter_outputs_one_json_object():
    line = JsonFormatter().format(_record("링크 생성"))

    entry = json.loads(line)
    assert entry["level"] == "info"
    assert entry["logger"] == "snip.test"
    assert entry["msg"] == "링크 생성"  # 한글을 \uXXXX 로 바꾸지 않는다
    assert "\n" not in line
    assert entry["ts"].endswith("+00:00")


def test_json_formatter_includes_extra_fields():
    entry = json.loads(JsonFormatter().format(_record(status=500, route="/{code}")))

    assert entry["status"] == 500
    assert entry["route"] == "/{code}"


def test_json_formatter_drops_uvicorn_color_message():
    entry = json.loads(JsonFormatter().format(_record(color_message="\x1b[36mhi\x1b[0m")))

    assert "color_message" not in entry


def test_json_formatter_includes_request_id_from_context():
    token = request_id_var.set("req-123")
    try:
        entry = json.loads(JsonFormatter().format(_record()))
    finally:
        request_id_var.reset(token)

    assert entry["request_id"] == "req-123"


def test_json_formatter_omits_request_id_outside_request():
    entry = json.loads(JsonFormatter().format(_record()))

    assert "request_id" not in entry


def test_json_formatter_includes_exception_type_and_stacktrace():
    try:
        raise ValueError("boom")
    except ValueError:
        record = _record(exc_info=sys.exc_info())

    entry = json.loads(JsonFormatter().format(record))

    assert entry["exc_type"] == "ValueError"
    assert entry["exc_message"] == "boom"
    assert "Traceback" in entry["stacktrace"]


def test_text_formatter_shows_request_id():
    token = request_id_var.set("req-9")
    try:
        record = logging.getLogger("snip.test").makeRecord(
            "snip.test", logging.INFO, __file__, 1, "hello", None, None
        )
    finally:
        request_id_var.reset(token)

    assert "[req-9] hello" in TextFormatter().format(record)


def test_setup_logging_is_idempotent_and_silences_uvicorn_access():
    setup_logging("json")
    setup_logging("json")

    assert len(logging.getLogger().handlers) == 1
    assert logging.getLogger("uvicorn.access").disabled


# ── RequestContextMiddleware ──────────────────────────────────


def test_response_has_generated_request_id(client):
    res = client.get("/api/links")

    assert len(res.headers[REQUEST_ID_HEADER]) == 32


def test_valid_incoming_request_id_is_reused(client):
    res = client.get("/api/links", headers={REQUEST_ID_HEADER: "abc-123.def_4"})

    assert res.headers[REQUEST_ID_HEADER] == "abc-123.def_4"


@pytest.mark.parametrize("bad", ["a b", "x" * 65, "evil id", ""])
def test_invalid_incoming_request_id_is_replaced(client, bad):
    res = client.get("/api/links", headers={REQUEST_ID_HEADER: bad.encode("utf-8")})

    assert res.headers[REQUEST_ID_HEADER] != bad
    assert len(res.headers[REQUEST_ID_HEADER]) == 32


def test_access_log_has_route_status_and_request_id(client, caplog):
    caplog.set_level(logging.INFO, logger="snip.access")

    res = client.get("/api/links")

    [log] = _access_logs(caplog)
    assert log.method == "GET"
    assert log.path == "/api/links"
    assert log.route == "/api/links"
    assert log.status == res.status_code == 401
    assert log.duration_ms >= 0
    entry = json.loads(JsonFormatter().format(log))
    # 접근 로그는 요청이 끝난 뒤 찍히지만 같은 요청 ID 를 가진다
    assert entry["request_id"] == res.headers[REQUEST_ID_HEADER]


def test_access_log_uses_route_template_for_short_codes(client, caplog):
    caplog.set_level(logging.INFO, logger="snip.access")

    client.get("/zzzzzz", follow_redirects=False)

    [log] = _access_logs(caplog)
    assert log.path == "/zzzzzz"
    assert log.route == "/{code}"


def test_metrics_scrape_is_not_access_logged(client, caplog):
    caplog.set_level(logging.INFO, logger="snip.access")

    client.get("/metrics")

    assert _access_logs(caplog) == []


def test_request_id_reaches_logs_inside_the_request(client, caplog, monkeypatch):
    # 엔드포인트 안(스레드 풀)에서 남긴 로그에도 같은 요청 ID 가 보여야 한다
    import app.api.deps as deps

    seen = {}
    original = deps.logger.info

    def capture(*args, **kwargs):
        seen["request_id"] = request_id_var.get()
        return original(*args, **kwargs)

    monkeypatch.setattr(deps.logger, "info", capture)

    res = client.get("/api/links", headers={"X-User-Id": "not-a-number"})

    assert seen["request_id"] == res.headers[REQUEST_ID_HEADER]
