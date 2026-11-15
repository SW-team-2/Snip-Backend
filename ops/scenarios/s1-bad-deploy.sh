#!/usr/bin/env bash
# 시나리오 1 — 잘못된 배포 (#31)
#
#   지금 운영 이미지에 버그 한 줄을 넣은 이미지를 서버에서만 만들어 배포한다 (Git · Jenkins · Docker Hub 를 거치지 않음).
#   → 리다이렉트(/{code})가 AttributeError 로 500 → SnipHigh5xxRate → AI 분석이 "직전 배포" 를 원인으로 지목하고
#     롤백 권장 → Discord 에서 [롤백 승인] → deployctl.sh rollback → 복구
#
#   기대 결과: 분석 action=rollback, 롤백 대상 = 지금 운영 태그. 승인 후 5xx 가 멈춘다.
#
# 승인을 APPROVAL_TIMEOUT(기본 15분) 안에 누르지 않거나 Ctrl-C 로 끝내면 스크립트가 직접 원래 이미지로 롤백한다.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

APPROVAL_TIMEOUT="${APPROVAL_TIMEOUT:-900}"
WATCH_AFTER_RECOVERY="${WATCH_AFTER_RECOVERY:-180}"   # 복구 뒤 알림 해결 보고가 오도록 트래픽을 더 흘리는 시간

ORIGINAL="" ORIGINAL_TAG="" FAULTY=""

restore() {
  local rc=$?
  set +e
  # 배포 도중 끝났다면 잠금을 먼저 푼다. 쥔 채로 롤백하면 deployctl.sh 가 이 스크립트의 잠금을 기다린다.
  exec 8>&- 2>/dev/null
  if [ -n "$FAULTY" ] && [ "$(current_image)" = "$FAULTY" ]; then
    log "아직 버그 이미지가 실행 중입니다. 원래 이미지($ORIGINAL_TAG)로 롤백합니다"
    if "$DEPLOY_DIR/deployctl.sh" rollback "$ORIGINAL_TAG" --by "scenario-s1" --reason "시나리오 1 자동 복구"; then
      event RESTORED_BY_SCRIPT "deployctl.sh rollback $ORIGINAL_TAG"
    else
      die "자동 롤백 실패. 직접 실행: cd $DEPLOY_DIR && ./deployctl.sh rollback $ORIGINAL_TAG"
    fi
  fi
  traffic_stop
  cleanup_data
  if [ -n "$FAULTY" ] && [ "$(current_image)" != "$FAULTY" ]; then
    docker rmi "$FAULTY" >/dev/null 2>&1 && log "버그 이미지를 지웠습니다: $FAULTY"
  fi
  [ -n "$EVENTS" ] && finish
  exit "$rc"
}

# 버그 이미지: 리다이렉트에서 없는 속성(url.original_link)을 읽게 바꾼다. 실제로 흔한 "이름 바꾸다 놓친" 버그.
build_faulty() {
  local ctx
  ctx=$(mktemp -d)
  cat >"$ctx/patch.py" <<'PY'
from pathlib import Path
p = Path("/app/app/api/redirect.py")
src = p.read_text()
old = 'if link_status(url) == "expired":'
new = 'if link_status(url.original_link) == "expired":'
if src.count(old) != 1:
    raise SystemExit("redirect.py 가 예상과 달라 버그를 넣지 못했습니다 (s1-bad-deploy.sh 의 patch 확인)")
p.write_text(src.replace(old, new))
PY
  cat >"$ctx/Dockerfile" <<EOF
FROM $ORIGINAL
USER root
COPY patch.py /tmp/patch.py
RUN python /tmp/patch.py && rm /tmp/patch.py
USER appuser
EOF
  docker build -q -t "$FAULTY" "$ctx" >/dev/null || die "버그 이미지를 만들지 못했습니다"
  rm -r "$ctx"
  docker run --rm --entrypoint grep "$FAULTY" -q original_link /app/app/api/redirect.py ||
    die "버그 이미지에 패치가 들어가지 않았습니다"
}

# Jenkins Deploy 단계와 같은 방식: .env 의 APP_IMAGE 교체 → fastapi-app 교체 → /healthz 확인 → 배포 이력 기록.
# Jenkins · 롤백과 같은 잠금 파일을 쓰고, 끝나면 바로 푼다 (승인 후 롤백이 잠금을 써야 한다).
deploy_faulty() {
  exec 8>"$DEPLOY_DIR/.deploy.lock"
  flock -w 60 8 || die "다른 배포 · 롤백이 진행 중입니다"
  local tmp
  tmp=$(mktemp "$DEPLOY_DIR/.env.XXXXXX")
  awk -v img="$FAULTY" '/^APP_IMAGE=/{print "APP_IMAGE=" img; next} {print}' "$DEPLOY_DIR/.env" >"$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$DEPLOY_DIR/.env"
  prod up -d --no-deps fastapi-app </dev/null >/dev/null 2>&1
  local _ healthy=0
  for _ in $(seq 1 15); do
    if prod exec -T fastapi-app python -c \
      "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz')" </dev/null >/dev/null 2>&1; then
      healthy=1
      break
    fi
    sleep 2
  done
  # /healthz 는 리다이렉트를 거치지 않으므로 버그가 있어도 통과한다 (실제 배포에서도 이렇게 놓친다)
  [ "$healthy" = 1 ] || die "버그 이미지가 시작되지 않았습니다"
  "$DEPLOY_DIR/deployctl.sh" record-deploy "$FAULTY" "scenario-s1" "s1" </dev/null
  flock -u 8
  exec 8>&-
}

main() {
  preflight
  ORIGINAL=$(current_image)
  ORIGINAL_TAG=${ORIGINAL##*:}
  FAULTY="${ORIGINAL%:*}:${ORIGINAL_TAG}-s1"
  # 롤백 대상(지금 태그)이 배포 이력에 있어야 승인 · 자동 복구가 된다
  grep -qF "\"image_tag\":\"$ORIGINAL_TAG\"" "$DEPLOY_DIR/deploy-history.jsonl" 2>/dev/null ||
    die "배포 이력에 지금 태그($ORIGINAL_TAG)가 없습니다. Jenkins 배포를 한 번 한 뒤 실행하세요"
  confirm "시나리오 1: $ORIGINAL_TAG 에 버그를 넣은 $FAULTY 를 운영에 배포하고, 롤백 승인으로 되돌립니다."

  begin s1-bad-deploy
  trap restore EXIT
  trap 'exit 130' INT TERM

  log "버그 이미지를 만듭니다: $FAULTY"
  build_faulty
  link_create
  traffic_start
  log "정상 트래픽 ${BASELINE_SECONDS}초"
  sleep "$BASELINE_SECONDS"

  deploy_faulty
  event FAULT "버그 이미지 배포 $FAULTY (리다이렉트 500)"

  local fault_at
  fault_at=$(now_iso)
  wait_alert SnipHigh5xxRate || true
  wait_report "$fault_at" || true

  log "Discord 보고의 [롤백 승인] 을 눌러 주세요. ${APPROVAL_TIMEOUT}초 안에 원래 이미지로 돌아오지 않으면 스크립트가 직접 롤백합니다"
  local waited=0
  while [ "$(current_image)" = "$FAULTY" ] && [ "$waited" -lt "$APPROVAL_TIMEOUT" ]; do
    sleep 5
    waited=$((waited + 5))
  done
  if [ "$(current_image)" = "$FAULTY" ]; then
    event APPROVAL_TIMEOUT "${APPROVAL_TIMEOUT}초 안에 승인 · 롤백이 없음"
    restore_now=1
  else
    event ROLLED_BACK "$(current_image)"
  fi
  if [ "${restore_now:-0}" = 1 ]; then
    "$DEPLOY_DIR/deployctl.sh" rollback "$ORIGINAL_TAG" --by "scenario-s1" --reason "시나리오 1 승인 시간 초과" &&
      event RESTORED_BY_SCRIPT "deployctl.sh rollback $ORIGINAL_TAG"
  fi

  wait_recovered 300
  log "알림 해결 보고가 오도록 ${WATCH_AFTER_RECOVERY}초 더 지켜봅니다"
  sleep "$WATCH_AFTER_RECOVERY"
}

main "$@"
