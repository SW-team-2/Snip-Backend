"""장애 복구 측정(loadtest/failover.py)의 RTO · RPO 계산."""

import importlib.util
import sys
from pathlib import Path

import pytest

# 측정 도구의 테스트라 tests/ (CI) 가 아니라 여기에 둔다. 실행: python -m pytest loadtest/
_spec = importlib.util.spec_from_file_location(
    "failover", Path(__file__).resolve().parent / "failover.py"
)
failover = importlib.util.module_from_spec(_spec)
sys.modules["failover"] = failover  # dataclass 가 모듈을 찾는다
_spec.loader.exec_module(failover)
Sample = failover.Sample

FAULT = 100.0


def reads(*pairs):
    """(시각, 응답 코드) → 읽기 요청 기록. 응답 시간은 10ms."""
    return [Sample(ts, "read", status, 0.01) for ts, status in pairs]


def test_rto_is_time_from_fault_to_first_success_after_last_failure():
    samples = reads(
        (98, 302), (99, 302),                       # 장애 전
        (100.5, 302),                               # 장애 직후 아직 성공
        (101, 0), (102, 500), (103, 0),             # 실패 구간
        (104, 302), (105, 302),                     # 복구
    )  # fmt: skip

    o = failover.analyze(samples, "read", FAULT)

    assert o.failed == 3 and o.total == 6
    assert o.first_fail == 101
    assert o.rto(FAULT) == pytest.approx(4.0)  # 100 → 104
    assert o.downtime() == pytest.approx(3.0)  # 101 → 104


def test_flapping_counts_until_the_last_failure():
    samples = reads((101, 0), (102, 302), (103, 0), (104, 302))

    o = failover.analyze(samples, "read", FAULT)

    assert o.rto(FAULT) == pytest.approx(4.0)


def test_no_failure_means_zero_rto():
    # API 가 여러 개라 하나가 죽어도 다른 Pod 가 응답한 경우
    o = failover.analyze(reads((99, 302), (101, 302), (102, 302)), "read", FAULT)

    assert o.failed == 0
    assert o.rto(FAULT) == 0.0


def test_never_recovered_is_none():
    o = failover.analyze(reads((99, 302), (101, 0), (102, 0)), "read", FAULT)

    assert o.rto(FAULT) is None
    assert o.downtime() is None


def test_write_success_is_201():
    samples = [Sample(101, "write", 201, 0.02, "abc"), Sample(102, "write", 302, 0.02)]

    o = failover.analyze(samples, "write", FAULT)

    assert o.failed == 1  # 쓰기에서 302 는 실패


def test_data_loss_compares_acknowledged_links_with_db():
    samples = [
        Sample(99, "write", 201, 0.01, "aaa"),
        Sample(101, "write", 201, 0.01, "bbb"),   # 응답은 받았는데 DB 에 없다 → 유실
        Sample(102, "write", 0, 2.0),             # 응답 못 받음 (저장됐을 수도)
        Sample(103, "read", 302, 0.01),
        Sample(104, "read", 302, 0.01),
        Sample(105, "read", 0, 2.0),
    ]  # fmt: skip
    db_codes = {"probe", "aaa", "zzz"}  # zzz: 응답은 실패였지만 저장된 링크

    loss = failover.data_loss(samples, db_codes, "probe", clicks_saved=1)

    assert loss.links_acked == 2
    assert loss.links_missing == ["bbb"]
    assert loss.links_unacked_saved == 1
    assert loss.clicks_redirected == 2
    assert loss.clicks_lost == 1


def test_production_address_is_refused():
    with pytest.raises(SystemExit):
        failover.main(["--target", "api", "--api", "http://163.239.77.77:8000", "--yes"])


def test_settle_waits_while_clicks_are_pending_in_queue(monkeypatch):
    # DB 장애 중 저장에 실패한 클릭은 큐에 pending 으로 남았다가 늦게 저장된다.
    # 클릭 수가 10초 넘게 그대로여도 큐가 비지 않았으면 유실로 세지 않고 기다린다.
    db = iter([8] * 8 + [10])
    backlog = iter([2] * 8 + [0])
    monkeypatch.setattr(failover, "db_snapshot", lambda uid, code: (set(), next(db)))
    monkeypatch.setattr(failover, "click_backlog", lambda: next(backlog))
    monkeypatch.setattr(failover.time, "sleep", lambda s: None)
    monkeypatch.setattr(failover, "log", lambda msg: None)
    _, clicks = failover.wait_clicks_settled(1, "probe", expected=10)
    assert clicks == 10


def test_settle_stops_when_queue_is_empty_and_count_is_stable(monkeypatch):
    # 큐가 비었는데 10초(2초 × 5) 동안 그대로면 더 오지 않는다 → 그 값으로 유실을 센다.
    monkeypatch.setattr(failover, "db_snapshot", lambda uid, code: (set(), 8))
    monkeypatch.setattr(failover, "click_backlog", lambda: 0)
    monkeypatch.setattr(failover.time, "sleep", lambda s: None)
    monkeypatch.setattr(failover, "log", lambda msg: None)
    _, clicks = failover.wait_clicks_settled(1, "probe", expected=10)
    assert clicks == 8
