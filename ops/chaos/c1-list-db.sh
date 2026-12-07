#!/usr/bin/env bash
# 실험 c1 — 목록 API DB 병목 (#71)
#
#   실험 DB 에 부하테스트용 대량 데이터(loadtest/seed.sql, 기본 링크 1만 · 클릭 50만)를 넣고
#   목록 API(GET /api/links?pageSize=100, 프론트와 같은 요청)에 초당 LIST_RPS 건을 LOAD_MINUTES 분 동안 보낸다.
#   → 목록 질의가 느려지고 DB 연결이 밀린다 → SnipChaosListLatencyHigh (p95 500ms 초과 2분), SnipChaosDbPoolSaturated
#   → AI 분석이 DB 병목을 원인으로 지목하고, 배포 문제가 아니므로 롤백은 권장하지 않아야 한다 (관찰 · 쿼리 개선).
#
#   원인 (해결 전 코드): 목록 API 가 클릭 수를 셀 때 clicks 전체를 url_id 로 묶은 뒤 내 링크와 조인한다.
#   링크가 몇 개 없는 사용자도 매 요청마다 클릭 50만 건을 모두 읽는다.
#
#   전후 비교가 공정하도록 부하는 항상 LOAD_MINUTES 분을 채운다 (알림이 울려도 일찍 멈추지 않는다).
#   결과 파일 끝에 "c1 측정" 표(k6 의 p50 · p95 · p99, 실패율, 처리 못 한 요청 수)가 붙는다.
#
# 넣은 대량 데이터(사용자 loadtest)는 after 실행에도 쓰므로 지우지 않는다. 실험 사용자(ops-chaos*)만 지운다.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

K6_IMAGE="${K6_IMAGE:-grafana/k6:2.3.0}"              # ops/scenarios/s3-load.sh 와 같은 버전
K6_NAME=""                                            # begin 뒤 $K6_PREFIX-<실행 ID>. cleanup.sh 가 남은 컨테이너를 지운다
LIST_RPS="${LIST_RPS:-20}"                            # 목록 API 초당 요청 수. 개선 전 코드는 요청마다 클릭 전체를 읽어 CPU 를 많이 쓴다
LOAD_MINUTES="${LOAD_MINUTES:-8}"                     # 알림 조건: 5분 p95 가 2분 이상 500ms 초과
LIST_AS="${LIST_AS:-chaos}"                           # chaos: 링크 1개인 실험 사용자 / loadtest: 링크 1만 개 사용자
SEED="${SEED:-1}"                                     # 1: 시작할 때 대량 데이터를 다시 채운다 (전후 같은 조건)
SEED_LINKS="${SEED_LINKS:-10000}"
SEED_CLICKS="${SEED_CLICKS:-500000}"
SEED_SKEW="${SEED_SKEW:-3}"
WATCH_AFTER_LOAD="${WATCH_AFTER_LOAD:-120}"

SUMMARY_JSON=""

# 저장소 그대로(ops/chaos) 또는 서버 복사본(~/snip-ops/chaos, loadtest 를 같이 복사) 둘 다 찾는다.
seed_sql() {
  local p
  for p in "${SEED_SQL:-}" "$CHAOS_DIR/../../loadtest/seed.sql" "$CHAOS_DIR/../loadtest/seed.sql"; do
    [ -n "$p" ] && [ -f "$p" ] && { echo "$p"; return 0; }
  done
  return 1
}

seed_data() {
  local sql
  sql=$(seed_sql) || die "loadtest/seed.sql 이 없습니다. 서버에 복사할 때 loadtest 도 함께: rsync -av ops/scenarios ops/chaos loadtest <서버>:~/snip-ops/"
  log "대량 데이터 채우기 (링크 ${SEED_LINKS}, 클릭 ${SEED_CLICKS}) — 몇십 초 걸린다"
  # shellcheck disable=SC2016
  kc exec -i snip-db-0 -c snip-db -- sh -c \
    'psql -q -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v links="$1" -v clicks="$2" -v skew="$3"' \
    _ "$SEED_LINKS" "$SEED_CLICKS" "$SEED_SKEW" <"$sql" >/dev/null ||
    die "대량 데이터를 넣지 못했습니다"
  event SEED "loadtest 사용자: 링크 $(db_psql <<<"SELECT count(*) FROM urls u JOIN users s ON s.id = u.user_id WHERE s.username = 'loadtest';"), 전체 클릭 $(db_psql <<<'SELECT count(*) FROM clicks;')"
}

k6_script() {
  cat <<'JS'
import http from "k6/http";
export const options = {
  scenarios: {
    list: {
      executor: "constant-arrival-rate",
      rate: Number(__ENV.RATE), timeUnit: "1s",
      duration: `${__ENV.MINUTES}m`,
      preAllocatedVUs: 50, maxVUs: 400,
    },
  },
  summaryTrendStats: ["avg", "p(50)", "p(95)", "p(99)", "max"],
  // 성공한 요청만의 응답 시간을 요약 파일에 남기려고 건다 (항상 통과한다)
  thresholds: { "http_req_duration{expected_response:true}": ["max>=0"] },
};
// 프론트와 같은 요청 (생성일 내림차순, 한 번에 100개)
export default function () {
  http.get(`${__ENV.TARGET}/api/links?page=1&pageSize=100&sort=createdAtDesc`, {
    headers: { "X-User-Id": __ENV.USER_ID }, timeout: "30s",
  });
}
JS
}

stop_load() {
  docker inspect "$K6_NAME" >/dev/null 2>&1 || return 0
  if [ "$(docker inspect -f '{{.State.Running}}' "$K6_NAME" 2>/dev/null)" = true ]; then
    docker kill --signal INT "$K6_NAME" >/dev/null 2>&1
    timeout 30 docker wait "$K6_NAME" >/dev/null 2>&1
  fi
  docker logs "$K6_NAME" >"${EVENTS%.events.tsv}.k6.txt" 2>&1
  docker rm -f "$K6_NAME" >/dev/null 2>&1
  event LOAD_STOP "k6 요약: ${EVENTS%.events.tsv}.k6.txt"
}

# k6 --summary-export 에서 목록 응답 시간과 실패율을 뽑는다.
k6_numbers() {
  python3 - "$SUMMARY_JSON" <<'PY'
import json, sys
try:
    m = json.load(open(sys.argv[1]))["metrics"]
except (OSError, ValueError, KeyError):
    print("- - - - - - -"); sys.exit()
# 응답 시간은 성공한 요청만 본다. 실패(시간 초과 · 연결 오류)는 0ms 로 섞여 p50 을 끌어내린다.
d = m.get("http_req_duration{expected_response:true}") or m.get("http_req_duration", {})
f = m.get("http_req_failed", {}).get("value", 0) * 100
reqs = m.get("http_reqs", {}).get("count", 0)
dropped = m.get("dropped_iterations", {}).get("count", 0)
g = lambda k: f"{d.get(k, 0):.0f}"
print(g("p(50)"), g("p(95)"), g("p(99)"), g("max"), f"{f:.2f}", int(reqs), int(dropped))
PY
}

restore() {
  local rc=$? out p50 p95 p99 max failed reqs dropped
  set +e
  stop_load
  traffic_stop
  cleanup_data
  if [ -n "$EVENTS" ]; then
    read -r p50 p95 p99 max failed reqs dropped < <(k6_numbers)
    event MEASURE "목록 API (성공한 요청) p50 ${p50}ms · p95 ${p95}ms · p99 ${p99}ms, 실패 ${failed}%, 요청 ${reqs} (처리 못 함 ${dropped})"
    out="${EVENTS%.events.tsv}.measure.md"   # finish 가 결과 끝에 붙인다 (timeline.sh 로 다시 만들어도 남음)
    {
      printf '\n## c1 측정 (k6: 목록 API 초당 %s건 × %s분, 사용자 %s)\n\n' "$LIST_RPS" "$LOAD_MINUTES" "$LIST_AS"
      printf '| p50 | p95 | p99 | 최대 | 실패율 | 요청 수 | 처리 못 한 요청 |\n|---|---|---|---|---|---|---|\n'
      printf '| %sms | %sms | %sms | %sms | %s%% | %s | %s |\n' "$p50" "$p95" "$p99" "$max" "$failed" "$reqs" "$dropped"
      printf '\n응답 시간은 성공한 요청 기준(k6 expected_response:true). 합격 기준(loadtest/README.md): 목록 p95 500ms, 에러율 1%% 미만.\n'
    } >"$out"
    finish
  fi
  exit "$rc"
}

main() {
  preflight
  docker image inspect "$K6_IMAGE" >/dev/null 2>&1 || docker pull -q "$K6_IMAGE" >/dev/null || die "k6 이미지를 받지 못했습니다"
  [ "$SEED" = 1 ] && { seed_sql >/dev/null || die "loadtest/seed.sql 이 없습니다 (SEED_SQL 로 경로 지정 또는 loadtest 를 함께 복사)"; }
  [ -z "$(k6_leftovers)" ] || die "k6 컨테이너가 남아 있습니다: $(k6_leftovers)(./cleanup.sh)"
  confirm "실험 c1: 실험 DB 에 클릭 ${SEED_CLICKS}건을 넣고 목록 API 에 초당 ${LIST_RPS}건을 ${LOAD_MINUTES}분 보냅니다. 공용 서버 CPU 를 씁니다."

  begin c1-list-db
  K6_NAME="$K6_PREFIX-$RUN_ID"
  trap restore EXIT
  trap 'exit 130' INT TERM

  [ "$SEED" = 1 ] && seed_data
  link_create
  local list_user="$SCN_USER_ID"
  if [ "$LIST_AS" = loadtest ]; then
    list_user=$(db_psql <<<"SELECT id FROM users WHERE username = 'loadtest';")
    [ -n "$list_user" ] || die "loadtest 사용자가 없습니다 (SEED=1 로 실행)"
  fi
  traffic_start
  log "정상 트래픽 ${BASELINE_SECONDS}초"
  sleep "$BASELINE_SECONDS"

  local script="${EVENTS%.events.tsv}.k6.js"
  SUMMARY_JSON="${EVENTS%.events.tsv}.k6.json"
  k6_script >"$script"
  chmod 644 "$script"
  # 결과 폴더에 요약(JSON)을 쓰도록 현재 사용자로 실행한다.
  docker run -d --name "$K6_NAME" --network host --user "$(id -u):$(id -g)" \
    -v "$script:/scenario.js:ro" -v "$RESULTS_DIR:/out" \
    -e TARGET="$API_URL" -e USER_ID="$list_user" -e RATE="$LIST_RPS" -e MINUTES="$LOAD_MINUTES" \
    "$K6_IMAGE" run --quiet --no-color --summary-export "/out/$(basename "$SUMMARY_JSON")" /scenario.js >/dev/null
  event FAULT "목록 API 부하 시작 (초당 ${LIST_RPS}건 × ${LOAD_MINUTES}분, X-User-Id=${list_user} ${LIST_AS})"

  local fault_at load_secs=$((LOAD_MINUTES * 60))
  fault_at=$(now_iso)
  if ALERT_TIMEOUT=$load_secs wait_alert SnipChaosListLatencyHigh; then
    wait_report "$fault_at" || true
  fi
  ALERT_TIMEOUT=10 wait_alert SnipChaosDbPoolSaturated || true

  log "부하가 끝날 때까지 기다립니다 (최대 ${LOAD_MINUTES}분)"
  timeout $((load_secs + 120)) docker wait "$K6_NAME" >/dev/null 2>&1 || true
  stop_load
  wait_recovered 300
  log "알림 해결 보고가 오도록 ${WATCH_AFTER_LOAD}초 더 지켜봅니다"
  sleep "$WATCH_AFTER_LOAD"
}

main "$@"
