"""장애 시나리오 도우미 (#31). 팀 서버에서 시나리오 스크립트(s*.sh)가 부른다.
표준 라이브러리만 쓴다.

  python3 scenario.py link     --api URL --name 이름          → "user_id link_id code" 출력
  python3 scenario.py traffic  --api URL --code C --link-id N --user-id N [--rps 2]
                                                         (종료될 때까지 보낸다)
  python3 scenario.py wait-alert  --name 알림 [--timeout 초] [--since UTC시각]   → firing 시각 출력
  python3 scenario.py wait-report --since ISO [--timeout 초]   → Discord 보고 시각 출력
  python3 scenario.py wait-healthy --api URL [--code C] [--max-latency 0.3] [--timeout 초]
                                                         → 복구 확인
  python3 scenario.py timeline --since ISO --until ISO --events 파일 --deploy-dir 폴더  → markdown

Prometheus · 에이전트는 호스트 포트가 없으므로 docker exec / docker logs 로 읽는다.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

UTC = timezone.utc  # 서버 python3 가 3.10 일 수 있어 datetime.UTC(3.11+) 대신 쓴다
PROMETHEUS = "snip-prometheus"
AGENT = "snip-ops-agent"
SCENARIO_URL = "https://example.com/ops-scenario"


# ── HTTP ────────────────────────────────────────────────────────────


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # 302 를 따라가지 않는다 (외부 사이트로 요청 금지)
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def http(method: str, url: str, body: dict | None = None, headers: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(
        url,
        data=data,
        method=method,
        headers={"Content-Type": "application/json", **(headers or {})},
    )
    try:
        with _opener.open(req, timeout=10) as res:
            return res.status, res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def cmd_link(args) -> None:
    """시나리오 전용 사용자와 링크를 만든다. 사용자는 이름으로 재진입한다(이미 있으면 200)."""
    status, body = http("POST", f"{args.api}/api/users", {"name": args.name})
    if status not in (200, 201):
        sys.exit(f"사용자 생성 실패: {status} {body[:200]!r}")
    user_id = json.loads(body)["data"]["id"]
    status, body = http(
        "POST", f"{args.api}/api/links", {"originalUrl": SCENARIO_URL}, {"X-User-Id": str(user_id)}
    )
    if status != 201:
        sys.exit(f"링크 생성 실패: {status} {body[:200]!r}")
    link = json.loads(body)["data"]
    print(user_id, link["id"], link["code"])


def cmd_traffic(args) -> None:
    """리다이렉트를 초당 rps 번, 10번에 1번은 통계 API 도 부른다.

    알림 규칙의 최소 트래픽(분당 3건)을 넘기 위해서다.
    """
    interval = 1 / args.rps
    n = 0
    while True:
        started = time.monotonic()
        try:
            http("GET", f"{args.api}/{args.code}")
            if n % 10 == 0:
                http(
                    "GET",
                    f"{args.api}/api/links/{args.link_id}/analytics",
                    headers={"X-User-Id": str(args.user_id)},
                )
        except OSError:
            pass  # API 가 내려가 있어도 계속 보낸다 (장애 상황 자체를 만들어야 한다)
        n += 1
        time.sleep(max(0.0, interval - (time.monotonic() - started)))


def cmd_wait_healthy(args) -> None:
    """/healthz 200 과 리다이렉트(--code) 302 가 max-latency 초 안에 오는 것을 3번 연속 확인.

    /healthz 만 보면 안 된다: 시나리오 1 의 버그는 리다이렉트에만 있어
    장애 중에도 /healthz 는 200 이다.
    """
    checks = [("/healthz", 200)] + ([(f"/{args.code}", 302)] if args.code else [])
    deadline = time.monotonic() + args.timeout
    ok = 0
    while time.monotonic() < deadline:
        good = True
        for path, expected in checks:
            started = time.monotonic()
            try:
                status, _ = http("GET", f"{args.api}{path}")
            except OSError:
                status = 0
            if status != expected or time.monotonic() - started > args.max_latency:
                good = False
                break
        ok = ok + 1 if good else 0
        if ok >= 3:
            return
        time.sleep(2)
    sys.exit(1)


# ── 관측 ────────────────────────────────────────────────────────────


def _docker(*args: str) -> str:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=False).stdout


def prom_get(path: str, **params: str) -> dict:
    query = urllib.parse.urlencode(params)
    out = _docker("exec", PROMETHEUS, "wget", "-qO-", f"http://localhost:9090{path}?{query}")
    return json.loads(out) if out else {}


def cmd_wait_alert(args) -> None:
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        for alert in prom_get("/api/v1/alerts").get("data", {}).get("alerts", []):
            if alert["labels"].get("alertname") == args.name and alert["state"] == "firing":
                at = alert.get("activeAt", "")
                # --since: 그 시각 뒤에 시작된 알림만 (이전 장애에서 아직 firing 인 알림은 건너뜀). 둘 다 UTC ISO 라 초 단위로 비교
                if args.since and at[:19] < args.since[:19]:
                    continue
                print(at)
                return
        time.sleep(10)
    sys.exit(1)


def agent_logs(since: str, until: str | None = None) -> list[tuple[str, str]]:
    """(UTC 시각, 메시지) 목록. docker logs --timestamps 의 시각을 쓴다."""
    args = ["logs", "--timestamps", "--since", since]
    if until:
        args += ["--until", until]
    proc = subprocess.run(["docker", *args, AGENT], capture_output=True, text=True, check=False)
    rows = []
    for line in (proc.stdout + proc.stderr).splitlines():
        ts, _, msg = line.partition(" ")
        rows.append((ts[:19] + "Z", msg))
    return sorted(rows)


def cmd_wait_report(args) -> None:
    deadline = time.monotonic() + args.timeout
    while time.monotonic() < deadline:
        for ts, msg in agent_logs(args.since):
            if "discord report sent" in msg and '"kind": "resolved"' not in msg:
                print(ts)
                return
        time.sleep(10)
    sys.exit(1)


# ── 결과 정리 ───────────────────────────────────────────────────────


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def alert_ranges(since: str, until: str) -> list[tuple[str, str, str]]:
    """(알림 이름, firing 시작, firing 마지막) — Prometheus ALERTS 시계열에서."""
    # ALERTS 를 그대로 범위 조회하면 시계열이 끊긴 뒤에도 마지막 값을 최대 5분
    # 이어 보여 준다(staleness).
    # 그러면 이미 해결된 이전 알림이 섞인다. 20초 창 안에 실제 표본이 있는 구간만 센다.
    res = prom_get(
        "/api/v1/query_range",
        query='last_over_time(ALERTS{alertstate="firing"}[20s])',
        start=str(_parse(since).timestamp()),
        end=str(_parse(until).timestamp()),
        step="15",
    )
    out = []
    for series in res.get("data", {}).get("result", []):
        name = series["metric"].get("alertname", "?")
        stamps = [float(t) for t, _ in series.get("values", [])]
        # 같은 알림이 해결됐다가 다시 울리면 표본 사이가 끊긴다. 끊긴 곳에서 구간을 나눈다.
        start = prev = None
        for t in stamps + [None]:
            if t is not None and prev is not None and t - prev <= 30:
                prev = t
                continue
            if start is not None:
                out.append(
                    (
                        name,
                        _iso(datetime.fromtimestamp(start, UTC)),
                        _iso(datetime.fromtimestamp(prev, UTC)),
                    )
                )
            start = prev = t
    return sorted(out, key=lambda r: r[1])


_INTERESTING = re.compile(
    r"alert job|analysis done|analysis usage|analysis failed|alert skipped|discord report sent|"
    r"alert resolved|audit:"
)


def _short(msg: str, limit: int = 400) -> str:
    msg = msg.split(" ", 3)[-1] if msg[:4].isdigit() else msg  # 앱 로그의 시각 · 레벨 접두어 제거
    return msg if len(msg) <= limit else msg[:limit] + "…"


def cmd_timeline(args) -> None:
    rows: list[tuple[str, str, str]] = []  # (시각, 출처, 내용)
    events = Path(args.events)
    if events.is_file():
        for line in events.read_text(encoding="utf-8").splitlines():
            ts, _, rest = line.partition("\t")
            name, _, detail = rest.partition("\t")
            rows.append((ts, "시나리오", f"{name} {detail}".strip()))
    for name, first, last in alert_ranges(args.since, args.until):
        rows.append((first, "Prometheus", f"{name} firing 시작 (마지막 확인 {last[11:19]})"))
    reports = []
    for ts, msg in agent_logs(args.since, args.until):
        if _INTERESTING.search(msg):
            rows.append((ts, "에이전트", _short(msg)))
        if "analysis done" in msg:
            reports.append((ts, msg))
    history = Path(args.deploy_dir) / "deploy-history.jsonl"
    if history.is_file():
        for line in history.read_text(encoding="utf-8").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            if args.since <= entry.get("ts", "") <= args.until:
                desc = f"{entry.get('type')} {entry.get('image_tag')}"
                if entry.get("type") == "rollback":
                    desc += (
                        f" (from {entry.get('from_image_tag')}, {entry.get('result')},"
                        f" by {entry.get('by')})"
                    )
                rows.append((entry["ts"], "배포 이력", desc))
    rows.sort()

    fault = next(
        (ts for ts, src, text in rows if src == "시나리오" and text.startswith("FAULT")), None
    )
    print(f"## 타임라인 ({args.since} ~ {args.until}, UTC)\n")
    print("| 시각(UTC) | 경과 | 출처 | 내용 |\n|---|---|---|---|")
    for ts, src, text in rows:
        elapsed = ""
        if fault:
            sec = int((_parse(ts) - _parse(fault)).total_seconds())
            elapsed = f"{'+' if sec >= 0 else '-'}{abs(sec) // 60}:{abs(sec) % 60:02d}"
        print(f"| {ts[11:19]} | {elapsed} | {src} | {text.replace('|', '/')} |")

    # 시나리오가 기다린 알림(ALERT_FIRING 사건)이 있으면 그 알림의 firing 을 쓴다
    awaited = next(
        (t.split()[1] for ts, s, t in rows if s == "시나리오" and t.startswith("ALERT_FIRING")),
        None,
    )
    print("\n## 소요 시간 (장애 시작 기준)\n")
    first = {
        "알림 firing": next(
            (
                ts
                for ts, s, t in rows
                if s == "Prometheus"
                and (not fault or ts >= fault)
                and (not awaited or t.startswith(awaited + " "))
            ),
            None,
        ),
        "에이전트 알림 수신": next(
            (ts for ts, s, t in rows if s == "에이전트" and "alert job" in t), None
        ),
        "분석 완료": next(
            (ts for ts, s, t in rows if s == "에이전트" and "analysis done" in t), None
        ),
        "Discord 보고": next(
            (ts for ts, s, t in rows if s == "에이전트" and "discord report sent" in t), None
        ),
        "롤백 승인": next((ts for ts, s, t in rows if s == "에이전트" and '"approved"' in t), None),
        "복구 확인": next(
            (ts for ts, s, t in rows if s == "시나리오" and t.startswith("RECOVERED")), None
        ),
    }
    print("| 단계 | 시각(UTC) | 장애 시작부터 |\n|---|---|---|")
    for name, ts in first.items():
        if ts and fault:
            sec = int((_parse(ts) - _parse(fault)).total_seconds())
            print(f"| {name} | {ts[11:19]} | {sec // 60}분 {sec % 60}초 |")
        else:
            print(f"| {name} | - | - |")

    print("\n## AI 보고 내용 (analysis done 의 report)\n")
    if not reports:
        print("(분석 기록 없음)")
    for ts, msg in reports:
        match = re.search(r"report=(\{.*\})\s*$", msg)
        body = match.group(1) if match else msg
        try:
            body = json.dumps(json.loads(body), ensure_ascii=False, indent=2)
        except json.JSONDecodeError:
            pass
        print(f"### {ts}\n```json\n{body}\n```")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("link")
    s.add_argument("--api", required=True)
    s.add_argument("--name", required=True)
    s = sub.add_parser("traffic")
    s.add_argument("--api", required=True)
    s.add_argument("--code", required=True)
    s.add_argument("--link-id", required=True)
    s.add_argument("--user-id", required=True)
    s.add_argument("--rps", type=float, default=2.0)
    s = sub.add_parser("wait-alert")
    s.add_argument("--name", required=True)
    s.add_argument("--timeout", type=int, default=600)
    s.add_argument("--since", default="", help="이 시각(UTC ISO) 뒤에 시작된 알림만 인정")
    s = sub.add_parser("wait-report")
    s.add_argument("--since", required=True)
    s.add_argument("--timeout", type=int, default=600)
    s = sub.add_parser("wait-healthy")
    s.add_argument("--api", required=True)
    s.add_argument("--code", help="이 단축 코드의 리다이렉트(302)도 확인")
    s.add_argument("--max-latency", type=float, default=0.3)
    s.add_argument("--timeout", type=int, default=300)
    s = sub.add_parser("timeline")
    s.add_argument("--since", required=True)
    s.add_argument("--until", required=True)
    s.add_argument("--events", required=True)
    s.add_argument("--deploy-dir", required=True)
    args = p.parse_args()
    {
        "link": cmd_link,
        "traffic": cmd_traffic,
        "wait-alert": cmd_wait_alert,
        "wait-report": cmd_wait_report,
        "wait-healthy": cmd_wait_healthy,
        "timeline": cmd_timeline,
    }[args.cmd](args)


if __name__ == "__main__":
    main()
