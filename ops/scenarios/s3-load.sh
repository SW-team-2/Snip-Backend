#!/usr/bin/env bash
# 시나리오 3 — 부하 (#31)
#
#   k6 로 운영 리다이렉트에 처리 한계를 넘는 요청(기본 초당 300건)을 보낸다
#   → 요청이 동시 처리 제한(DB 연결 15개)에서 줄을 서고 응답이 느려짐 → SnipRedirectLatencyHigh (p95 > 300ms, 5분)
#   → AI 분석이 요청 수 급증 · DB 연결 포화를 근거로 "부하" 를 원인으로 지목. 배포 · 코드 문제가 아니므로 롤백 비권장.
#
#   기대 결과: 분석 action=observe(또는 none). 원인에 요청 수 · db_pool 지표가 인용된다.
#
# 공용 서버의 CPU 를 크게 쓴다. 다른 팀에 미리 알리고, 보고가 오면 바로 부하를 멈춘다.
# 기준선 측정(loadtest/reports/2026-12-05-baseline/)에서 리다이렉트 한계는 초당 약 210건이었다. 알림이 안 울리면 LOAD_RATE 를 올린다.
set -euo pipefail
# 지연 알림은 5분 동안 이어져야 울리므로 기본 대기 시간을 늘린다 (lib.sh 보다 먼저 정해야 적용된다)
ALERT_TIMEOUT="${ALERT_TIMEOUT:-660}"
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

LOAD_RATE="${LOAD_RATE:-300}"             # 초당 요청 수
LOAD_MAX_MINUTES="${LOAD_MAX_MINUTES:-12}" # 보고가 안 와도 이 시간이 지나면 멈춘다
K6_IMAGE="${K6_IMAGE:-grafana/k6:2.3.0}"
K6_NAME=snip-scenario-k6
WATCH_AFTER_RECOVERY="${WATCH_AFTER_RECOVERY:-180}"

# k6 는 Ctrl-C(SIGINT)를 받으면 지금까지의 요약(요청 수 · 응답 시간)을 출력하고 끝난다. 그 출력을 결과로 남긴다.
stop_load() {
  docker inspect "$K6_NAME" >/dev/null 2>&1 || return 0
  docker kill --signal INT "$K6_NAME" >/dev/null 2>&1
  timeout 30 docker wait "$K6_NAME" >/dev/null 2>&1
  docker logs "$K6_NAME" >"${EVENTS%.events.tsv}.k6.txt" 2>&1
  docker rm -f "$K6_NAME" >/dev/null 2>&1
  event LOAD_STOP "k6 요약: ${EVENTS%.events.tsv}.k6.txt"
}

restore() {
  local rc=$?
  set +e
  stop_load
  # 클릭이 많이 쌓였을 수 있다 (초당 LOAD_RATE 건 × 시간). 운영 통계에서 지운다.
  cleanup_data
  [ -n "$EVENTS" ] && finish
  exit "$rc"
}

k6_script() {
  cat <<'JS'
import http from "k6/http";
export const options = {
  scenarios: {
    redirect: {
      executor: "constant-arrival-rate",
      rate: Number(__ENV.RATE), timeUnit: "1s",
      duration: `${__ENV.MINUTES}m`,
      preAllocatedVUs: 200, maxVUs: 1500,
    },
  },
  summaryTrendStats: ["avg", "p(50)", "p(95)", "p(99)", "max"],
};
// 302 를 따라가지 않는다 (원본 사이트로 요청이 나가지 않게)
export default function () {
  http.get(`${__ENV.TARGET}/${__ENV.CODE}`, { redirects: 0, timeout: "30s" });
}
JS
}

main() {
  preflight
  docker image inspect "$K6_IMAGE" >/dev/null 2>&1 || docker pull -q "$K6_IMAGE" >/dev/null || die "k6 이미지를 받지 못했습니다"
  confirm "시나리오 3: 운영 리다이렉트에 초당 ${LOAD_RATE}건을 최대 ${LOAD_MAX_MINUTES}분 보냅니다. 공용 서버 CPU 를 크게 씁니다."

  begin s3-load
  trap restore EXIT
  trap 'exit 130' INT TERM

  link_create
  # 호스트 네트워크로 API_URL(localhost:8000)에 그대로 요청한다. 결과 요약은 k6 컨테이너 로그에 남는다.
  # (-d 로 띄우면 표준 입력이 전달되지 않으므로 스크립트는 파일로 마운트한다)
  local script="${EVENTS%.events.tsv}.k6.js"
  k6_script >"$script"
  chmod 644 "$script"
  docker run -d --name "$K6_NAME" --network host -v "$script:/scenario.js:ro" \
    -e TARGET="$API_URL" -e CODE="$SCN_CODE" -e RATE="$LOAD_RATE" -e MINUTES="$LOAD_MAX_MINUTES" \
    "$K6_IMAGE" run --quiet --no-color /scenario.js >/dev/null
  event FAULT "부하 시작 (초당 ${LOAD_RATE}건 → /$SCN_CODE)"

  local fault_at
  fault_at=$(now_iso)
  wait_alert SnipRedirectLatencyHigh || true
  wait_report "$fault_at" || true

  stop_load
  wait_recovered 300
  log "알림 해결 보고가 오도록 ${WATCH_AFTER_RECOVERY}초 더 지켜봅니다"
  sleep "$WATCH_AFTER_RECOVERY"
}

main "$@"
