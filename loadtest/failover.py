#!/usr/bin/env python3
"""장애 복구 측정: RTO(복구 시간) · RPO(데이터 유실). 개발 환경(snip-dev) 전용.

팀 서버(kubectl 이 되는 sogang004)에서 실행한다. 표준 라이브러리만 쓴다 (python3 3.10 이상).

    python3 loadtest/failover.py --target api --label baseline
    python3 loadtest/failover.py --target db  --label baseline

  --target api    API Pod 하나를 강제 삭제
  --target db     DB 를 강제 삭제.
                  단일 PostgreSQL 이면 snip-db-0, DB 복제(CloudNativePG)면 현재 primary
  --target redis  Redis master Pod 를 강제 삭제 (Redis Sentinel 이 있을 때)

흐름
  1. 측정 전용 사용자 · 링크를 만든다 (사용자 이름 failover-<시각>)
  2. 계속 요청을 보낸다: 읽기(리다이렉트 GET /{code}) 초당 5건,
     쓰기(링크 생성 POST /api/links) 초당 2건.
     요청마다 시각 · 응답 코드 · 응답 시간을 기록한다
  3. --before 초 정상 상태를 잰 뒤 대상 Pod 를 강제 삭제한다 (--graceful 이면 정상 종료)
  4. 마지막 실패 뒤 --stable 초 동안 실패가 없으면 멈춘다 (최대 --max-after 초)
  5. 잰다
       RTO  장애 시작부터 다시 성공하기 시작한 시각까지 (읽기 · 쓰기 각각, 큰 쪽이 전체 RTO)
       RPO  링크: 생성 성공(201) 응답을 받은 링크가 DB 에 모두 있는가
            클릭: 리다이렉트 성공(302) 수와 DB 에 저장된 클릭 수의 차이
  6. 결과를 loadtest/results/failover-<라벨>-<대상>-<시각>.md (+ 요청 원본 .tsv) 로 남기고
     측정용 데이터를 지운다 (--keep 이면 남긴다)

안전장치
  - 개발 환경(snip-dev)만 대상으로 한다. 운영은 지원하지 않는다
  - --target db 는 시작 전에 pg_dump 백업을 ~/snip-db-backups 에 받는다 (--no-backup 으로 끔)
  - 시작 전에 확인을 묻는다 (--yes 로 건너뜀)

k6 부하와 함께 재려면 sogang012 에서 k6 load 를 먼저 시작한 뒤 이 스크립트를 실행한다
(loadtest/README.md).
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

NAMESPACE = "snip-dev"
KUBECTL = os.environ.get("KUBECTL", "kubectl")  # 테스트에서 가짜 kubectl 로 바꾼다
PROBE_URL = "https://example.com/failover"
REQUEST_TIMEOUT = 2.0  # 이보다 늦은 응답은 실패로 센다 (사용자는 기다리지 않는다)
CNPG_PRIMARY = "cnpg.io/cluster=snip-pg,cnpg.io/instanceRole=primary"
REDIS_PODS = ("snip-redis-0", "snip-redis-1", "snip-redis-2")
CLICK_STREAM = "snip:clicks"  # app/services/click_queue.py 의 STREAM
RESULTS_DIR = Path(__file__).resolve().parent / "results"
BACKUP_DIR = Path.home() / "snip-db-backups"


def log(msg: str) -> None:
    print(f"[{datetime.now():%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


# ── kubectl · DB ─────────────────────────────────────────────────────


def kube(*args: str, stdin: str | None = None, check: bool = True) -> str:
    res = subprocess.run(
        [KUBECTL, "-n", NAMESPACE, *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if check and res.returncode != 0:
        raise RuntimeError(f"kubectl {' '.join(args)} 실패: {res.stderr.strip()[:300]}")
    return res.stdout.strip()


def db_is_cnpg() -> bool:
    selector = kube(
        "get", "svc", "db", "-o", r"jsonpath={.spec.selector.cnpg\.io/cluster}", check=False
    )
    return selector == "snip-pg"


def db_pod() -> tuple[str, str]:
    """(현재 DB primary Pod, 컨테이너)."""
    if db_is_cnpg():
        name = kube("get", "pod", "-l", CNPG_PRIMARY, "-o", "jsonpath={.items[0].metadata.name}")
        return name, "postgres"
    return "snip-db-0", "snip-db"


def psql(sql: str) -> str:
    """현재 primary 에서 SQL 을 실행하고 결과(-tA)를 돌려준다."""
    pod, container = db_pod()
    if container == "postgres":  # CloudNativePG: Pod 안에서 postgres(peer 인증)
        cmd = ["psql", "-d", "snip", "-tA", "-f", "-"]
        return kube("exec", "-i", pod, "-c", container, "--", *cmd, stdin=sql)
    return kube(
        "exec",
        "-i",
        pod,
        "-c",
        container,
        "--",
        "sh",
        "-c",
        'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA -f -',
        stdin=sql,
    )


def backup_db() -> Path:
    BACKUP_DIR.mkdir(mode=0o700, exist_ok=True)
    out = BACKUP_DIR / f"{NAMESPACE}-before-failover-{datetime.now():%Y%m%d-%H%M%S}.dump"
    pod, container = db_pod()
    if container == "postgres":
        cmd = [
            KUBECTL,
            "-n",
            NAMESPACE,
            "exec",
            pod,
            "-c",
            container,
            "--",
            "pg_dump",
            "-d",
            "snip",
            "-Fc",
        ]
    else:
        cmd = [
            KUBECTL,
            "-n",
            NAMESPACE,
            "exec",
            pod,
            "-c",
            container,
            "--",
            "sh",
            "-c",
            'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc',
        ]
    with open(out, "wb") as f:
        res = subprocess.run(cmd, stdout=f, stderr=subprocess.PIPE, timeout=600)
    if res.returncode != 0 or out.stat().st_size == 0:
        raise RuntimeError(f"백업 실패: {res.stderr.decode()[:300]}")
    out.chmod(0o600)
    return out


def redis_master() -> str:
    """Sentinel 이 알려 주는 현재 master Pod 이름.

    방금 지운 Pod 의 Sentinel 은 답하지 못하므로 3개에 차례로 묻는다.
    """
    for pod in REDIS_PODS:
        raw = kube(
            "exec",
            pod,
            "-c",
            "sentinel",
            "--",
            "redis-cli",
            "-p",
            "26379",
            "sentinel",
            "get-master-addr-by-name",
            "snip",
            check=False,
        )
        if raw:
            return raw.splitlines()[0].split(".")[0]
    return ""


def click_backlog() -> int | None:
    """Write-behind 큐(Redis Stream)에 남은 클릭 수. 저장에 실패해 pending 으로 남은 것도 포함한다.

    click-writer 는 DB 에 커밋한 뒤에야 XACK · XDEL 하므로,
    길이가 0 이면 받은 클릭을 모두 저장한 것이다.
    Redis 가 없거나(기준선) 읽지 못하면 None.
    """
    master = redis_master()
    if not master:
        return None
    raw = kube("exec", master, "-c", "redis", "--", "redis-cli", "XLEN", CLICK_STREAM, check=False)
    try:
        return int(raw.split()[-1])
    except (ValueError, IndexError):
        return None


def find_target(target: str) -> str:
    if target == "api":
        pods = kube(
            "get",
            "pod",
            "-l",
            "app.kubernetes.io/name=snip-api",
            "--field-selector=status.phase=Running",
            "-o",
            "jsonpath={.items[*].metadata.name}",
        ).split()
        if not pods:
            raise RuntimeError("실행 중인 snip-api Pod 가 없습니다")
        return pods[0]
    if target == "db":
        return db_pod()[0]
    master = redis_master()
    if not master:
        raise RuntimeError("Redis Sentinel 이 없습니다 (scale-out 적용 뒤에 쓸 수 있습니다)")
    return master


def pod_uid(name: str) -> str:
    """Pod 의 UID. 없으면 빈 문자열. 같은 이름으로 다시 만들어져도 UID 는 바뀐다."""
    return kube("get", "pod", name, "-o", "jsonpath={.metadata.uid}", check=False)


def describe_state(target: str) -> str:
    """장애 뒤 상태 한 줄 (새 primary · master 이름, 준비된 API 수)."""
    try:
        if target == "api":
            return "API 준비 " + kube(
                "get",
                "deploy",
                "snip-api",
                "-o",
                "jsonpath={.status.readyReplicas}/{.spec.replicas}",
            )
        if target == "db":
            return f"DB primary {db_pod()[0]}" + (" (CloudNativePG)" if db_is_cnpg() else "")
        return f"Redis master {redis_master() or '?'}"
    except (RuntimeError, subprocess.TimeoutExpired, IndexError):
        return "상태 확인 실패"


# ── HTTP ─────────────────────────────────────────────────────────────


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # 302 를 따라가지 않는다 (외부 사이트 요청 금지)
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http(
    method: str,
    url: str,
    body: dict | None = None,
    headers: dict | None = None,
    timeout: float = REQUEST_TIMEOUT,
) -> tuple[int, bytes]:
    """(응답 코드, 본문). 연결 실패 · 시간 초과는 0."""
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with _opener.open(req, timeout=timeout) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except (OSError, ValueError):
        return 0, b""


# ── 측정 ─────────────────────────────────────────────────────────────


@dataclass
class Sample:
    ts: float  # 요청을 보낸 시각 (epoch 초)
    kind: str  # read | write
    status: int  # 0: 연결 실패 · 시간 초과
    latency: float  # 초
    code: str = ""  # write 성공 시 만든 링크 코드

    @property
    def ok(self) -> bool:
        return self.status == (302 if self.kind == "read" else 201)


@dataclass
class Recorder:
    api: str
    user_id: int
    probe_code: str
    read_interval: float
    write_interval: float
    samples: list[Sample] = field(default_factory=list)
    stop: threading.Event = field(default_factory=threading.Event)

    def _loop(self, kind: str, interval: float) -> None:
        n = 0
        next_at = time.monotonic()
        while not self.stop.is_set():
            ts, t0 = time.time(), time.monotonic()
            if kind == "read":
                status, _ = http("GET", f"{self.api}/{self.probe_code}")
                code = ""
            else:
                n += 1
                status, body = http(
                    "POST",
                    f"{self.api}/api/links",
                    {"originalUrl": f"{PROBE_URL}/{n}"},
                    {"X-User-Id": str(self.user_id)},
                )
                code = json.loads(body)["data"]["code"] if status == 201 else ""
            self.samples.append(Sample(ts, kind, status, time.monotonic() - t0, code))
            next_at += interval
            self.stop.wait(max(0.0, next_at - time.monotonic()))

    def start(self) -> list[threading.Thread]:
        threads = [
            threading.Thread(target=self._loop, args=("read", self.read_interval), daemon=True),
            threading.Thread(target=self._loop, args=("write", self.write_interval), daemon=True),
        ]
        for t in threads:
            t.start()
        return threads

    def last_failure(self, since: float) -> float | None:
        fails = [s.ts for s in list(self.samples) if s.ts >= since and not s.ok]
        return max(fails) if fails else None


@dataclass
class Outage:
    total: int  # 장애 뒤 요청 수
    failed: int  # 그중 실패
    first_fail: float | None
    recovered: float | None  # 마지막 실패 뒤 첫 성공 시각
    p95_before: float
    p95_after: float
    max_after: float

    def rto(self, fault: float) -> float | None:
        """장애 시작 → 다시 성공. 실패가 없었으면 0, 끝까지 복구되지 않았으면 None."""
        if self.first_fail is None:
            return 0.0
        return None if self.recovered is None else self.recovered - fault

    def downtime(self) -> float | None:
        """첫 실패 → 다시 성공 (실제로 응답하지 못한 시간)."""
        if self.first_fail is None:
            return 0.0
        return None if self.recovered is None else self.recovered - self.first_fail


def p95(values: list[float]) -> float:
    if len(values) < 2:
        return values[0] if values else 0.0
    return statistics.quantiles(values, n=20, method="inclusive")[18]


def analyze(samples: list[Sample], kind: str, fault: float) -> Outage:
    rows = sorted((s for s in samples if s.kind == kind), key=lambda s: s.ts)
    before = [s.latency for s in rows if s.ts < fault and s.ok]
    after = [s for s in rows if s.ts >= fault]
    fails = [s for s in after if not s.ok]
    first_fail = fails[0].ts if fails else None
    recovered = None
    if fails:
        later_ok = [s.ts for s in after if s.ts > fails[-1].ts and s.ok]
        recovered = later_ok[0] if later_ok else None
    ok_after = [s.latency for s in after if s.ok]
    return Outage(
        total=len(after),
        failed=len(fails),
        first_fail=first_fail,
        recovered=recovered,
        p95_before=p95(before),
        p95_after=p95(ok_after),
        max_after=max((s.latency for s in after), default=0.0),
    )


@dataclass
class DataLoss:
    links_acked: int  # 생성 성공(201) 응답을 받은 링크
    links_missing: list[str]  # 그중 DB 에 없는 링크 (= 유실)
    links_unacked_saved: int  # 응답은 실패였지만 DB 에는 저장된 링크 (유실 아님, 참고)
    clicks_redirected: int  # 리다이렉트 성공(302) 수
    clicks_saved: int  # DB 에 저장된 클릭 수

    @property
    def clicks_lost(self) -> int:
        return max(0, self.clicks_redirected - self.clicks_saved)


def data_loss(
    samples: list[Sample], db_codes: set[str], probe_code: str, clicks_saved: int
) -> DataLoss:
    acked = {s.code for s in samples if s.kind == "write" and s.ok}
    db_codes = db_codes - {probe_code}
    return DataLoss(
        links_acked=len(acked),
        links_missing=sorted(acked - db_codes),
        links_unacked_saved=len(db_codes - acked),
        clicks_redirected=sum(1 for s in samples if s.kind == "read" and s.ok),
        clicks_saved=clicks_saved,
    )


# ── 측정용 데이터 ────────────────────────────────────────────────────


def setup_probe(api: str, name: str) -> tuple[int, str]:
    status, body = http("POST", f"{api}/api/users", {"name": name}, timeout=10)
    if status not in (200, 201):
        raise RuntimeError(f"측정 사용자를 만들지 못했습니다: {status}")
    user_id = json.loads(body)["data"]["id"]
    status, body = http(
        "POST",
        f"{api}/api/links",
        {"originalUrl": f"{PROBE_URL}/probe"},
        {"X-User-Id": str(user_id)},
        timeout=10,
    )
    if status != 201:
        raise RuntimeError(f"측정 링크를 만들지 못했습니다: {status}")
    return user_id, json.loads(body)["data"]["code"]


def db_snapshot(user_id: int, probe_code: str) -> tuple[set[str], int]:
    """(측정 사용자의 링크 코드, 측정 링크의 클릭 수)."""
    out = psql(
        f"SELECT code FROM urls WHERE user_id = {int(user_id)};\n"
        f"SELECT '#clicks ' || count(*) FROM clicks c JOIN urls u ON u.id = c.url_id "
        f"WHERE u.code = '{probe_code}';\n"
    )
    codes, clicks = set(), 0
    for line in out.splitlines():
        if line.startswith("#clicks "):
            clicks = int(line.split()[1])
        elif line.strip():
            codes.add(line.strip())
    return codes, clicks


def wait_clicks_settled(
    user_id: int, probe_code: str, expected: int, timeout: float = 180
) -> tuple[set[str], int]:
    """클릭 저장이 끝날 때까지 기다린다 (Write-behind 면 큐가 비워질 때까지 늦게 들어온다).

    DB 장애 중 저장에 실패한 클릭은 pending 으로 남았다가 CLAIM_IDLE_MS(60초) 뒤에 다시 저장된다
    (app/workers/click_writer.py, 30초마다 확인 → 최대 약 90초). 그래서 큐에 남은 것이 있으면
    클릭 수가 한동안 그대로여도 계속 기다린다. timeout 은 이 90초보다 넉넉해야 한다.
    """
    deadline, last, same = time.monotonic() + timeout, -1, 0
    while True:
        try:
            codes, clicks = db_snapshot(user_id, probe_code)
        except RuntimeError as exc:  # DB 가 아직 준비되지 않았다
            log(f"DB 조회 대기: {exc}")
            codes, clicks = set(), -1
        if clicks >= expected:
            return codes, clicks
        backlog = click_backlog()
        if backlog:
            log(f"클릭 큐에 {backlog}건 남음 (저장 대기)")
            same = 0
        else:
            same = same + 1 if clicks == last and clicks >= 0 else 0
        # 큐가 비었고 10초 동안 그대로면 더 오지 않는다
        if same >= 5 or time.monotonic() > deadline:
            if clicks < 0:
                raise RuntimeError("DB 를 조회하지 못했습니다")
            return codes, clicks
        last = clicks
        time.sleep(2)


def cleanup(user_id: int) -> None:
    uid = int(user_id)
    psql(
        f"DELETE FROM clicks WHERE url_id IN (SELECT id FROM urls WHERE user_id = {uid});\n"
        f"DELETE FROM urls WHERE user_id = {uid};\n"
        f"DELETE FROM users WHERE id = {uid};\n"
    )


# ── 결과 ─────────────────────────────────────────────────────────────


def fmt_s(v: float | None) -> str:
    return "복구 안 됨" if v is None else f"{v:.1f}초"


def fmt_ms(v: float) -> str:
    return f"{v * 1000:.0f}ms"


def report(
    args,
    target_pod: str,
    fault: float,
    end: float,
    read: Outage,
    write: Outage,
    loss: DataLoss,
    state_after: str,
    backup: Path | None,
    events: list[str],
) -> str:
    rtos = [read.rto(fault), write.rto(fault)]
    total_rto = None if None in rtos else max(rtos)
    link_rpo = f"{len(loss.links_missing)}건 유실" if loss.links_missing else "유실 0"
    lines = [
        f"# 장애 복구 측정: {args.label} / {args.target}",
        "",
        f"- 시각: {datetime.fromtimestamp(fault):%Y-%m-%d %H:%M:%S} (장애 시작)",
        f"- 대상: `{NAMESPACE}` 의 `{target_pod}` "
        f"{'정상 종료' if args.graceful else '강제 삭제(--grace-period=0 --force)'}",
        f"- 장애 뒤 상태: {state_after}",
        f"- API: {args.api}, 읽기 {1 / args.read_interval:.0f}건/초 · "
        f"쓰기 {1 / args.write_interval:.0f}건/초",
        f"- 백업: {backup or '없음'}",
        "",
        "## 요약",
        "",
        "| RTO (전체) | RPO: 링크 | RPO: 클릭 |",
        "| --- | --- | --- |",
        f"| {fmt_s(total_rto)} | {link_rpo} / 저장 응답 {loss.links_acked}건 "
        f"| {loss.clicks_lost}건 유실 / 리다이렉트 {loss.clicks_redirected}건 |",
        "",
        "## 복구 시간 (장애 시작 이후)",
        "",
        "| 요청 | 실패 / 전체 | 첫 실패 | 다시 성공 (RTO) | 응답 못 한 시간 "
        "| p95 (장애 전 → 후) | 최대 응답 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name, o in (("읽기 (리다이렉트)", read), ("쓰기 (링크 생성)", write)):
        first = "-" if o.first_fail is None else f"+{o.first_fail - fault:.1f}초"
        lines.append(
            f"| {name} | {o.failed} / {o.total} | {first} | {fmt_s(o.rto(fault))} | "
            f"{fmt_s(o.downtime())} | {fmt_ms(o.p95_before)} → {fmt_ms(o.p95_after)} | "
            f"{fmt_ms(o.max_after)} |"
        )
    lines += [
        "",
        "## 데이터 유실",
        "",
        f"- 링크: 생성 성공(201) 응답 {loss.links_acked}건 중 DB 에 없는 것 "
        f"**{len(loss.links_missing)}건**"
        + (f" ({', '.join(loss.links_missing[:10])})" if loss.links_missing else ""),
        f"- 링크(참고): 응답은 실패였지만 DB 에 저장된 것 {loss.links_unacked_saved}건 "
        "(응답 직전에 끊긴 요청. 유실이 아니다)",
        f"- 클릭: 리다이렉트 성공(302) {loss.clicks_redirected}건, DB 저장 {loss.clicks_saved}건 → "
        f"**{loss.clicks_lost}건 유실**",
        "",
        "## 사건",
        "",
        *[f"- {e}" for e in events],
        "",
        f"측정 시간: 장애 전 {args.before}초 + 장애 뒤 {end - fault:.0f}초. "
        f"응답이 {REQUEST_TIMEOUT:.0f}초를 넘으면 실패로 센다.",
        "RTO 는 장애 시작부터 마지막 실패 뒤 첫 성공까지. 실패가 없으면 0.",
    ]
    return "\n".join(lines) + "\n"


# ── 실행 ─────────────────────────────────────────────────────────────


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--target", choices=["api", "db", "redis"], required=True)
    p.add_argument("--label", default="test", help="결과 파일 이름 (예: baseline, lb, replica)")
    p.add_argument("--api", default="http://127.0.0.1:8888", help="개발 API 주소")
    p.add_argument("--before", type=int, default=20, help="장애 전 정상 상태 측정(초)")
    p.add_argument("--stable", type=int, default=20, help="마지막 실패 뒤 이만큼 성공하면 끝(초)")
    p.add_argument("--max-after", type=int, default=300, help="장애 뒤 최대 측정 시간(초)")
    p.add_argument("--read-interval", type=float, default=0.2)
    p.add_argument("--write-interval", type=float, default=0.5)
    p.add_argument("--graceful", action="store_true", help="강제 삭제 대신 정상 종료")
    p.add_argument("--no-backup", action="store_true", help="--target db 의 사전 백업을 끈다")
    p.add_argument("--keep", action="store_true", help="측정용 데이터를 남긴다")
    p.add_argument("--yes", action="store_true", help="확인 질문을 건너뛴다")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    args.api = args.api.rstrip("/")
    if urllib.parse.urlsplit(args.api).port in (8000, 8080):
        sys.exit("운영 주소(8000 · 8080)는 측정하지 않습니다. 개발 API(8888)를 쓰세요.")

    status, _ = http("GET", f"{args.api}/healthz", timeout=5)
    if status != 200:
        sys.exit(f"API 가 정상이 아닙니다 ({args.api}/healthz → {status})")
    target_pod = find_target(args.target)
    log(f"대상: {NAMESPACE}/{target_pod} ({args.target}), 현재 {describe_state(args.target)}")

    if not args.yes:
        answer = input(
            f"\n{NAMESPACE} 의 {target_pod} 를 "
            f"{'정상 종료' if args.graceful else '강제 삭제'}합니다. "
            "팀에 알렸나요? 계속할까요? [y/N] "
        )
        if answer.strip().lower() != "y":
            print("취소했습니다.")
            return 1

    backup = None
    if args.target == "db" and not args.no_backup:
        log("DB 백업 중 (pg_dump)")
        backup = backup_db()
        log(f"백업: {backup} ({backup.stat().st_size // 1024}KB)")

    user_id, probe_code = setup_probe(args.api, f"failover-{datetime.now():%m%d%H%M%S}")
    log(f"측정 사용자 {user_id}, 측정 링크 /{probe_code}")
    rec = Recorder(args.api, user_id, probe_code, args.read_interval, args.write_interval)
    threads = rec.start()
    events: list[str] = []
    started = time.time()

    try:
        log(f"정상 상태 {args.before}초")
        time.sleep(args.before)

        delete = ["delete", "pod", target_pod, "--wait=false"]
        if not args.graceful:
            delete += ["--grace-period=0", "--force"]
        old_uid = pod_uid(target_pod)
        fault = time.time()
        kube(*delete)
        events.append(f"+0.0초 {target_pod} {'정상 종료' if args.graceful else '강제 삭제'}")
        log(f"장애: {target_pod} 삭제")

        replaced, next_check = False, 0.0
        while True:
            time.sleep(0.5)
            now = time.time()
            # 지운 Pod 가 실제로 사라지거나 새로 만들어졌는지 (정상 종료면 한동안 응답을 계속한다)
            if not replaced and now >= next_check:
                next_check = now + 2
                if pod_uid(target_pod) != old_uid:
                    replaced = True
                    events.append(f"+{now - fault:.1f}초 {target_pod} 가 사라지거나 새 Pod 로 바뀜")
            last = rec.last_failure(fault)
            quiet = now - (last if last is not None else fault)
            if replaced and now - fault >= args.stable and quiet >= args.stable:
                break
            if now - fault >= args.max_after:
                events.append(f"+{now - fault:.0f}초 최대 측정 시간이 지나 멈춤")
                log("최대 측정 시간이 지났습니다")
                break
        end = time.time()
    finally:
        rec.stop.set()
        for t in threads:
            t.join(timeout=5)

    state_after = describe_state(args.target)
    events.append(f"+{end - fault:.1f}초 측정 끝. {state_after}")
    samples = list(rec.samples)
    read, write = analyze(samples, "read", fault), analyze(samples, "write", fault)

    log("저장 확인 (클릭이 늦게 저장될 수 있어 잠시 기다린다)")
    redirected = sum(1 for s in samples if s.kind == "read" and s.ok)
    codes, clicks = wait_clicks_settled(user_id, probe_code, redirected)
    loss = data_loss(samples, codes, probe_code, clicks)

    RESULTS_DIR.mkdir(exist_ok=True)
    stamp = datetime.fromtimestamp(started).strftime("%Y%m%d-%H%M%S")
    stem = RESULTS_DIR / f"failover-{args.label}-{args.target}-{stamp}"
    with open(f"{stem}.tsv", "w") as f:
        f.write("ts\tsince_fault\tkind\tstatus\tlatency_ms\tcode\n")
        for s in sorted(samples, key=lambda s: s.ts):
            f.write(
                f"{s.ts:.3f}\t{s.ts - fault:.3f}\t{s.kind}\t{s.status}\t"
                f"{s.latency * 1000:.0f}\t{s.code}\n"
            )
    text = report(args, target_pod, fault, end, read, write, loss, state_after, backup, events)
    Path(f"{stem}.md").write_text(text)

    if not args.keep:
        try:
            cleanup(user_id)
        except RuntimeError as exc:
            log(f"측정용 데이터를 지우지 못했습니다 (사용자 id {user_id}): {exc}")

    print(text)
    log(f"결과: {stem}.md (요청 원본 {stem}.tsv)")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except RuntimeError as exc:
        sys.exit(f"중단: {exc}")
