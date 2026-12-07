#!/usr/bin/env bash
# c5 — 단축 코드 무작위 대입 (#75)
#
#   실험 링크 SEED_LINKS 개를 'c5' + 소문자·숫자 2자(36^2 = 1,296개 공간) 코드로 만들고,
#   k6 가 같은 공간을 고정 시드로 섞은 순서로 초당 SCAN_RATE 건 대입한다 (SCAN_DURATION 초).
#   → 없는 코드(404)가 리다이렉트의 절반을 넘음 → SnipChaosCodeScan → AI 분석 · Discord 보고
#   기대 판단: 원인 = 대입 공격 · 요청 폭주, 권장 조치 = 요청 제한 · 차단, 롤백 비권장
#
#   공격자와 정상 사용자는 같은 호스트에서 NodePort 로 들어가므로 API 에는 같은 IP 로 보인다.
#   프록시 뒤의 서로 다른 사용자를 재현하려고 k6 가 서로 다른 X-Forwarded-For 를 보낸다
#     - 공격자 ATTACKER_IP (기본 203.0.113.10) → 무작위 코드
#     - 정상 사용자 USER_IP (기본 198.51.100.7) → 실험 링크, 응답 시간을 잰다
#   배경 트래픽(traffic_start)은 헤더 없이 보낸다 (알림 규칙의 최소 트래픽용).
#
# 개선 전후 (같은 SCAN_SEED 면 같은 링크 · 같은 대입 순서):
#   MODE=before: 해결 머지 직전 main 이미지(dev-N, 요청 제한 없음)
#   MODE=after : 해결이 들어간 main 이미지(dev-M) + 설정. 실행 전에 서버에서
#     ./set-image.sh dev-M          (이미지 교체 + 실험용 배포 이력, #125)
#     kubectl -n snip-chaos set env deploy/snip-api RATE_LIMIT_ENABLED=true FORWARDED_ALLOW_IPS=10.244.0.0/16
#     kubectl -n snip-chaos rollout status deploy/snip-api
#   시작할 때 요청 제한과 X-Forwarded-For 반영을 확인하고, MODE 와 맞지 않으면 시작하지 않는다.
#   (after 에서 다른 X-Forwarded-For 가 같은 IP 로 묶이면 FORWARDED_ALLOW_IPS 가 NodePort 의 접속 주소를
#    포함하지 않는 것이다. snip-chaos 의 5005 는 공개하지 않으므로 FORWARDED_ALLOW_IPS='*' 로 두어도 된다)
#
# 결과: ~/snip-chaos-results/c5-code-scan-<before|after>-<시각>.md 끝에 "c5 결과"
#       (찾아낸 링크 수, 대입 요청 상태별 수, 정상 사용자 p95, 요청 제한 지표, 429 응답 형식)
#       k6 요약 원본은 같은 이름의 .k6.json · .k6.txt
#
# after 에서는 공격 IP 가 곧 차단돼 404 가 늘지 않으므로 SnipChaosCodeScan 이 울리지 않는 것이 정상이다
# (ALERT_TIMEOUT 이 지나면 넘어간다).
set -euo pipefail
SCAN_DURATION="${SCAN_DURATION:-300}"            # 대입 시간(초)
# 알림은 대입 중에만 기다린다 (lib.sh 보다 먼저 정해야 적용된다)
ALERT_TIMEOUT="${ALERT_TIMEOUT:-$SCAN_DURATION}"
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

SEED_LINKS="${SEED_LINKS:-100}"                  # 만들 실험 링크 수 (1,296 개 공간 중)
SCAN_RATE="${SCAN_RATE:-30}"                     # 대입 초당 요청 수. 알림 조건(404 초당 1건 초과)보다 충분히 커야 한다
SCAN_SEED="${SCAN_SEED:-75}"                     # 실험 링크 선택 · 대입 순서. before / after 를 같은 값으로
USER_RPS="${USER_RPS:-1}"                        # k6 정상 사용자의 초당 리다이렉트 (응답 시간 측정용)
ATTACKER_IP="${ATTACKER_IP:-203.0.113.10}"
USER_IP="${USER_IP:-198.51.100.7}"
CODE_PREFIX=c5
K6_IMAGE="${K6_IMAGE:-grafana/k6:2.3.0}"
K6_NAME=""                                       # begin 뒤 $K6_PREFIX-<실행 ID>. cleanup.sh 정리 대상
SCAN_STARTED=""
LIMITED_AT_START=""                              # 대입 직전 snip_rate_limited_total (reason=값 ...)

# ── k6 ──────────────────────────────────────────────────────────────

k6_script() {
  cat <<'JS'
import http from "k6/http";
import exec from "k6/execution";
import { Counter, Trend } from "k6/metrics";

// 'c5' + 소문자·숫자 2자 전체를 고정 시드로 섞는다 (VU 마다 같은 순서)
const CHARS = "abcdefghijklmnopqrstuvwxyz0123456789";
const codes = [];
for (const a of CHARS) for (const b of CHARS) codes.push(__ENV.PREFIX + a + b);
function mulberry32(a) {
  return function () {
    a |= 0; a = (a + 0x6d2b79f5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
const rand = mulberry32(Number(__ENV.SEED));
for (let i = codes.length - 1; i > 0; i--) {
  const j = Math.floor(rand() * (i + 1));
  [codes[i], codes[j]] = [codes[j], codes[i]];
}

const scanStatus = { 302: new Counter("scan_302"), 404: new Counter("scan_404"), 429: new Counter("scan_429") };
const scanOther = new Counter("scan_other");
const scanFound = new Counter("scan_found");   // 첫 바퀴에서 302 → 찾아낸 링크 (중복 없음)
const userMs = new Trend("user_redirect_ms", true);
const userStatus = { 302: new Counter("user_302"), 429: new Counter("user_429") };
const userOther = new Counter("user_other");

const seconds = `${__ENV.SECONDS}s`;
export const options = {
  scenarios: {
    scan: { executor: "constant-arrival-rate", exec: "scan", rate: Number(__ENV.RATE), timeUnit: "1s",
            duration: seconds, preAllocatedVUs: 50, maxVUs: 300 },
    user: { executor: "constant-arrival-rate", exec: "user", rate: Number(__ENV.USER_RPS), timeUnit: "1s",
            duration: seconds, preAllocatedVUs: 5, maxVUs: 50 },
  },
  summaryTrendStats: ["avg", "p(50)", "p(95)", "p(99)", "max"],
};

// 302 를 따라가지 않는다 (원본 사이트로 요청이 나가지 않게). name 태그로 URL 별 시계열을 만들지 않는다.
function get(code, ip, name) {
  return http.get(`${__ENV.TARGET}/${code}`, {
    redirects: 0, timeout: "10s", headers: { "X-Forwarded-For": ip }, tags: { name },
  });
}

export function scan() {
  const i = exec.scenario.iterationInTest;
  const res = get(codes[i % codes.length], __ENV.ATTACKER_IP, "scan");
  (scanStatus[res.status] || scanOther).add(1);
  if (res.status === 302 && i < codes.length) scanFound.add(1);
}

export function user() {
  const res = get(__ENV.CODE, __ENV.USER_IP, "user");
  userMs.add(res.timings.duration);
  (userStatus[res.status] || userOther).add(1);
}

export function handleSummary(data) {
  const m = (name, key = "count") => (data.metrics[name] ? data.metrics[name].values[key] : 0);
  const text = [
    `scan: found=${m("scan_found")} 302=${m("scan_302")} 404=${m("scan_404")} 429=${m("scan_429")} other=${m("scan_other")}`,
    `user: 302=${m("user_302")} 429=${m("user_429")} other=${m("user_other")} p95=${m("user_redirect_ms", "p(95)")}ms`,
  ].join("\n");
  return { [__ENV.SUMMARY]: JSON.stringify(data), stdout: text + "\n" };
}
JS
}

scan_start() {
  local base script
  base=$(basename "${EVENTS%.events.tsv}")
  script="$RESULTS_DIR/$base.k6.js"
  k6_script >"$script"
  chmod 644 "$script"
  LIMITED_AT_START=$(rate_limited_now)  # k6 가 첫 요청을 보내기 전에 기록
  # 호스트 네트워크로 API_URL(localhost:5005)에 그대로 요청한다. 결과 폴더를 마운트해 요약을 파일로 남긴다.
  docker run -d --name "$K6_NAME" --network host --user "$(id -u):$(id -g)" \
    -v "$RESULTS_DIR:/out" \
    -e TARGET="$API_URL" -e PREFIX="$CODE_PREFIX" -e SEED="$SCAN_SEED" \
    -e RATE="$SCAN_RATE" -e SECONDS="$SCAN_DURATION" -e USER_RPS="$USER_RPS" \
    -e ATTACKER_IP="$ATTACKER_IP" -e USER_IP="$USER_IP" -e CODE="$SCN_CODE" \
    -e SUMMARY="/out/$base.k6.json" \
    "$K6_IMAGE" run --quiet --no-color "/out/$base.k6.js" >/dev/null
  SCAN_STARTED=$(date +%s)
  event FAULT "대입 시작 (초당 ${SCAN_RATE}건 · ${SCAN_DURATION}초, 공격 IP $ATTACKER_IP, 공간 ${CODE_PREFIX}?? 1,296개 중 실험 링크 ${SEED_LINKS}개)"
}

# 대입을 끝까지 기다린다(wait=1) 또는 바로 멈춘다. k6 는 SIGINT 를 받아도 요약을 남긴다.
scan_stop() {
  docker inspect "$K6_NAME" >/dev/null 2>&1 || return 0
  if [ "${1:-}" = wait ]; then
    log "대입이 끝나기를 기다립니다 (최대 $((SCAN_DURATION + 60))초)"
    timeout $((SCAN_DURATION + 60)) docker wait "$K6_NAME" >/dev/null 2>&1 || true
  fi
  docker kill --signal INT "$K6_NAME" >/dev/null 2>&1 || true
  timeout 30 docker wait "$K6_NAME" >/dev/null 2>&1 || true
  docker logs "$K6_NAME" >"${EVENTS%.events.tsv}.k6.txt" 2>&1 || true
  docker rm -f "$K6_NAME" >/dev/null 2>&1 || true
  event SCAN_STOP "$(tail -n 2 "${EVENTS%.events.tsv}.k6.txt" | tr '\n' ' ')"
}

# ── 실험 링크 · 사전 확인 · 결과 (python3 표준 라이브러리) ─────────────

c5_py() {
  PYTHONIOENCODING=utf-8 python3 - "$@" <<'PY'
import json, random, string, sys, time, urllib.error, urllib.request

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None

opener = urllib.request.build_opener(NoRedirect)

def req(method, url, body=None, headers=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(url, data=data, method=method,
                               headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with opener.open(r, timeout=10) as res:
            return res.status, dict(res.headers), res.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()

cmd, args = sys.argv[1], sys.argv[2:]

if cmd == "seed":
    # 실험 링크: 고정 시드로 고른 코드. 사용자 이름이 CHAOS_RUN_USER(이번 실행)로 시작해야 cleanup_data 가 지운다.
    api, name, n, seed, prefix = args[0], args[1], int(args[2]), int(args[3]), args[4]
    space = [prefix + a + b for a in string.ascii_lowercase + string.digits
             for b in string.ascii_lowercase + string.digits]
    status, _, body = req("POST", f"{api}/api/users", {"name": name})
    if status not in (200, 201):
        sys.exit(f"사용자 생성 실패: {status} {body[:200]!r}")
    uid = json.loads(body)["data"]["id"]
    for code in random.Random(seed).sample(space, n):
        status, _, body = req("POST", f"{api}/api/links",
                              {"originalUrl": "https://example.com/ops-chaos-c5", "customCode": code},
                              {"X-User-Id": str(uid)})
        if status != 201:
            sys.exit(f"실험 링크 /{code} 생성 실패: {status} {body[:200]!r} (남은 실험 데이터는 ./cleanup.sh)")
        time.sleep(0.1)  # /api 요청 제한(초당 20건)에 걸리지 않게
    print(n)

elif cmd == "check":
    # 요청 제한이 MODE 와 맞는지, X-Forwarded-For 로 사용자를 구분하는지 확인하고 429 응답을 기록한다.
    mode, api, code, user_id, out = args
    def burst(url, ip, limit, headers=None):
        for i in range(limit):
            status, hdrs, body = req("GET", url, headers={"X-Forwarded-For": ip, **(headers or {})})
            if status == 429:
                return i + 1, status, hdrs, body
        return limit, status, hdrs, body
    n1, s1, h1, b1 = burst(f"{api}/{code}", "198.51.100.250", 60)
    if mode == "before":
        if s1 == 429:
            sys.exit("MODE=before 인데 429 가 나옵니다. 요청 제한이 없는 이미지 · 설정인지 확인하세요")
        print("요청 제한 없음 (리다이렉트 60번 연속 허용)")
        sys.exit(0)
    if s1 != 429:
        sys.exit("MODE=after 인데 리다이렉트 60번에 429 가 없습니다. 이미지 · RATE_LIMIT_ENABLED=true 를 확인하세요")
    s2, _, _ = req("GET", f"{api}/{code}", headers={"X-Forwarded-For": "198.51.100.251"})
    if s2 == 429:
        sys.exit("다른 X-Forwarded-For 도 429 입니다. FORWARDED_ALLOW_IPS 가 NodePort 접속 주소를 포함하는지 확인하세요")
    n3, s3, h3, b3 = burst(f"{api}/api/links", "198.51.100.252", 150, {"X-User-Id": user_id})
    pick = lambda h: {k: v for k, v in h.items() if k.lower() in ("retry-after", "content-type", "cache-control")}
    title = b1.decode("utf-8", "replace").split("<title>")[-1].split("</title>")[0]
    with open(out, "w", encoding="utf-8") as f:
        f.write("### 429 응답 형식\n\n")
        f.write(f"- `GET /{{code}}`: {n1}번째 요청에 {s1}, 헤더 `{json.dumps(pick(h1), ensure_ascii=False)}`, 제목 \"{title}\"\n")
        f.write(f"- `GET /api/links`: {n3}번째 요청에 {s3}, 헤더 `{json.dumps(pick(h3), ensure_ascii=False)}`, "
                f"본문 `{b3.decode('utf-8', 'replace')}`\n")
        f.write(f"- 다른 X-Forwarded-For 의 리다이렉트: {s2} (IP 별로 따로 센다)\n")
    print(f"요청 제한 확인: 리다이렉트 {n1}번째 429, 다른 IP {s2}, /api {n3}번째 {s3}")

elif cmd == "report":
    # k6 요약(handleSummary JSON)과 요청 제한 지표를 결과 markdown 에 붙인다.
    k6_json, seeds, rate_limited, check_md = args
    try:
        metrics = json.load(open(k6_json, encoding="utf-8"))["metrics"]
    except (OSError, ValueError, KeyError):
        metrics = {}
    def m(name, key="count"):
        v = metrics.get(name, {}).get("values", {}).get(key, 0)
        return round(v) if key == "count" else round(v, 1)
    print("## c5 결과\n")
    print("| 항목 | 값 |\n| --- | --- |")
    print(f"| 대입으로 찾아낸 링크 | {m('scan_found')} / {seeds} |")
    print(f"| 대입 요청 (302 / 404 / 429 / 기타) | {m('scan_302')} / {m('scan_404')} / {m('scan_429')} / {m('scan_other')} |")
    print(f"| 정상 사용자 리다이렉트 p95 · p99 (ms) | {m('user_redirect_ms', 'p(95)')} · {m('user_redirect_ms', 'p(99)')} |")
    print(f"| 정상 사용자 응답 (302 / 429 / 기타) | {m('user_302')} / {m('user_429')} / {m('user_other')} |")
    print(f"| snip_rate_limited_total 증가 (대입 중) | {rate_limited or '없음'} |")
    print()
    try:
        print(open(check_md, encoding="utf-8").read())
    except OSError:
        pass
PY
}

# 지금 요청 제한 지표 값 (reason 별, 예: "rate=2 scan_block=8980")
rate_limited_now() {
  prom_query 'sum by (reason) (snip_rate_limited_total{job="snip-chaos-api"})' 2>/dev/null |
    python3 -c 'import json,sys
try: r=json.load(sys.stdin)["data"]["result"]
except Exception: r=[]
print(" ".join("%s=%.0f" % (x["metric"].get("reason", "?"), float(x["value"][1])) for x in r))' || true
}

# 대입 시작부터 지금까지 요청 제한 지표 증가량 (reason 별).
# increase() 는 구간 끝을 추정으로 늘려 실제보다 크게 나온다(c5 after: 실제 8,980 → 9,107).
# 그래서 대입 직전 값과 지금 값을 직접 뺀다. 대입 직전에 없던 reason 은 0 에서 시작한 것으로 본다.
# 실험 중 Pod 가 재시작되면 카운터가 0 으로 돌아가 값이 틀어진다(c5 는 Pod 1개, 5분이라 해당 없음).
rate_limited_increase() {
  [ -n "$SCAN_STARTED" ] || return 0
  python3 -c 'import sys
a = dict(x.split("=") for x in sys.argv[1].split())
b = dict(x.split("=") for x in sys.argv[2].split())
print(", ".join("%s %d" % (k, int(b[k]) - int(a.get(k, 0))) for k in sorted(b)))' \
    "$LIMITED_AT_START" "$(rate_limited_now)" || true
}

# ── 흐름 ────────────────────────────────────────────────────────────

restore() {
  local rc=$?
  set +e
  local limited
  limited=$(rate_limited_increase)
  scan_stop
  traffic_stop
  cleanup_data
  if [ -n "$EVENTS" ]; then
    finish
    local base="${EVENTS%.events.tsv}"
    c5_py report "$base.k6.json" "$SEED_LINKS" "$limited" "$base.429.md" >>"$base.md"
  fi
  exit "$rc"
}

main() {
  case "$SEED_LINKS" in '' | *[!0-9]*) die "SEED_LINKS 는 1~1296 입니다" ;; esac
  [ "$SEED_LINKS" -ge 1 ] && [ "$SEED_LINKS" -le 1296 ] || die "SEED_LINKS 는 1~1296 입니다"
  preflight
  docker image inspect "$K6_IMAGE" >/dev/null 2>&1 || docker pull -q "$K6_IMAGE" >/dev/null || die "k6 이미지를 받지 못했습니다"
  [ -z "$(k6_leftovers)" ] || die "k6 컨테이너가 남아 있습니다: $(k6_leftovers)(./cleanup.sh)"
  confirm "c5 단축 코드 대입 (MODE=$MODE): 실험 링크 ${SEED_LINKS}개를 만들고 초당 ${SCAN_RATE}건을 ${SCAN_DURATION}초 대입합니다."

  begin c5-code-scan
  K6_NAME="$K6_PREFIX-$RUN_ID"
  trap restore EXIT
  trap 'exit 130' INT TERM

  link_create
  c5_py check "$MODE" "$API_URL" "$SCN_CODE" "$SCN_USER_ID" "${EVENTS%.events.tsv}.429.md" >&2 ||
    die "요청 제한 상태가 MODE=$MODE 와 맞지 않습니다"
  c5_py seed "$API_URL" "${CHAOS_RUN_USER}-c5" "$SEED_LINKS" "$SCAN_SEED" "$CODE_PREFIX" >/dev/null ||
    die "실험 링크를 만들지 못했습니다"
  event SEED "실험 링크 ${SEED_LINKS}개 (${CODE_PREFIX}??, SCAN_SEED=$SCAN_SEED)"

  traffic_start
  log "정상 트래픽 ${BASELINE_SECONDS}초"
  sleep "$BASELINE_SECONDS"

  scan_start
  local fault_at
  fault_at=$(now_iso)
  if wait_alert SnipChaosCodeScan; then
    wait_report "$fault_at" || true
  fi
  scan_stop wait

  wait_recovered 300
}

main "$@"
