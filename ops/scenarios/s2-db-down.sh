#!/usr/bin/env bash
# 시나리오 2 — DB 중지 (#31)
#
#   snip-db 를 멈춘다 → 리다이렉트 · 통계 · /healthz 가 500 / 503 → SnipHigh5xxRate
#   → AI 분석이 로그(OperationalError: DB 연결 실패)와 컨테이너 상태를 근거로 DB 를 원인으로 지목
#   → 배포가 원인이 아니므로 롤백은 권장하지 않아야 한다.
#
#   기대 결과: 분석 action=none 또는 observe. 롤백 버튼이 붙었다면 [거절] 을 누르고 결과에 기록한다.
#
# AI 보고가 오거나 시간이 다 되면 DB 를 다시 켠다. Ctrl-C 로 끝내도 DB 는 다시 켜진다.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

HOLD_AFTER_REPORT="${HOLD_AFTER_REPORT:-30}"          # 보고 뒤 DB 를 더 멈춰 두는 시간
WATCH_AFTER_RECOVERY="${WATCH_AFTER_RECOVERY:-180}"
DB_STOPPED=0

restore() {
  local rc=$?
  set +e
  if [ "$DB_STOPPED" = 1 ] || [ "$(docker inspect -f '{{.State.Running}}' snip-db 2>/dev/null)" != true ]; then
    log "snip-db 를 다시 켭니다"
    if prod up -d --wait db </dev/null >/dev/null 2>&1; then
      DB_STOPPED=0
      event DB_STARTED
    else
      log "경고: snip-db 를 켜지 못했습니다. 직접 실행: cd $DEPLOY_DIR && docker compose up -d --wait db"
    fi
  fi
  traffic_stop
  cleanup_data
  [ -n "$EVENTS" ] && finish
  exit "$rc"
}

main() {
  preflight
  confirm "시나리오 2: 운영 DB(snip-db)를 멈춥니다. 그동안 운영 API 가 500 을 응답합니다 (최대 약 $(((ALERT_TIMEOUT + REPORT_TIMEOUT + HOLD_AFTER_REPORT) / 60))분)."

  begin s2-db-down
  trap restore EXIT
  trap 'exit 130' INT TERM

  link_create
  traffic_start
  log "정상 트래픽 ${BASELINE_SECONDS}초"
  sleep "$BASELINE_SECONDS"

  docker stop snip-db >/dev/null
  DB_STOPPED=1
  event FAULT "snip-db 중지"

  local fault_at
  fault_at=$(now_iso)
  wait_alert SnipHigh5xxRate || true
  wait_report "$fault_at" || true
  sleep "$HOLD_AFTER_REPORT"

  prod up -d --wait db </dev/null >/dev/null 2>&1
  DB_STOPPED=0
  event DB_STARTED
  wait_recovered 300
  log "알림 해결 보고가 오도록 ${WATCH_AFTER_RECOVERY}초 더 지켜봅니다"
  sleep "$WATCH_AFTER_RECOVERY"
}

main "$@"
