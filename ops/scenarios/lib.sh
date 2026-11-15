# 시나리오 스크립트 공통 함수 (#31). s*.sh 가 source 한다. 직접 실행하지 않는다.
# shellcheck shell=bash

SCENARIO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="${DEPLOY_DIR:-$HOME/snip-backend}"        # 운영 배포 폴더 (docker-compose.yml · .env · deployctl.sh)
API_URL="${API_URL:-http://localhost:5001}"           # 운영 API (팀 서버에서 실행)
RESULTS_DIR="${RESULTS_DIR:-$HOME/snip-scenario-results}"
SCENARIO_USER="${SCENARIO_USER:-ops-scenario}"        # 시나리오 데이터 전용 사용자. 끝나면 이 사용자의 데이터를 지운다
TRAFFIC_RPS="${TRAFFIC_RPS:-2}"                       # 알림 규칙은 분당 3건 이상일 때만 판단한다
ALERT_TIMEOUT="${ALERT_TIMEOUT:-600}"                 # 알림이 firing 될 때까지 기다리는 최대 초
REPORT_TIMEOUT="${REPORT_TIMEOUT:-300}"               # firing 뒤 Discord 보고까지 기다리는 최대 초
BASELINE_SECONDS="${BASELINE_SECONDS:-60}"            # 장애 전에 정상 트래픽을 흘리는 시간

STARTED_AT=""
EVENTS=""
TRAFFIC_PID=""
SCN_USER_ID="" SCN_LINK_ID="" SCN_CODE=""

now_iso() { date -u +%Y-%m-%dT%H:%M:%SZ; }

log() { printf '[%s] %s\n' "$(date +%H:%M:%S)" "$*" >&2; }

# 결과 타임라인에 들어갈 사건. FAULT(장애 시작) · RECOVERED(복구 확인) 는 소요 시간 계산의 기준이다.
event() {
  printf '%s\t%s\t%s\n' "$(now_iso)" "$1" "${2:-}" >>"$EVENTS"
  log "$1 ${2:-}"
}

die() { log "중단: $*"; exit 1; }

prod() { (cd "$DEPLOY_DIR" && docker compose "$@"); }

current_image() { grep '^APP_IMAGE=' "$DEPLOY_DIR/.env" | tail -n1 | cut -d= -f2-; }

begin() {
  local name=$1
  STARTED_AT=$(now_iso)
  mkdir -p "$RESULTS_DIR"
  EVENTS="$RESULTS_DIR/${name}-$(date -u +%Y%m%dT%H%M%SZ).events.tsv"
  : >"$EVENTS"
}

preflight() {
  command -v docker >/dev/null || die "docker 가 없습니다"
  command -v python3 >/dev/null || die "python3 가 없습니다"
  [ -f "$DEPLOY_DIR/.env" ] || die "운영 배포 폴더가 아닙니다: $DEPLOY_DIR (DEPLOY_DIR 로 지정)"
  [ -x "$DEPLOY_DIR/deployctl.sh" ] || die "$DEPLOY_DIR/deployctl.sh 가 없습니다 (#27 배포 후 생김)"
  local c
  for c in snip-api snip-db snip-prometheus snip-alertmanager; do
    [ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" = true ] || die "$c 가 실행 중이 아닙니다"
  done
  if [ "$(docker inspect -f '{{.State.Running}}' snip-ops-agent 2>/dev/null)" != true ]; then
    log "경고: snip-ops-agent 가 없습니다. 알림은 Discord 안전망으로만 가고 AI 분석은 기록되지 않습니다"
  fi
  # 이미 울리고 있는 알림이 있으면 결과가 섞인다. IGNORE_FIRING 에 적은 알림 이름(공백 구분)은 무시한다.
  local firing
  firing=$(docker exec snip-prometheus wget -qO- 'http://localhost:9090/api/v1/alerts' |
    IGNORE="${IGNORE_FIRING:-}" python3 -c 'import json,os,sys; skip=set(os.environ["IGNORE"].split()); print(" ".join(a["labels"]["alertname"] for a in json.load(sys.stdin)["data"]["alerts"] if a["state"]=="firing" and a["labels"]["alertname"] not in skip))')
  [ -z "$firing" ] || die "이미 firing 중인 알림이 있습니다: $firing (해결된 뒤 실행)"
}

confirm() {
  [ "${YES:-}" = 1 ] && return 0
  printf '\n%s\n운영 환경(%s)에 실제로 장애를 만듭니다. 팀에 공지했나요? 계속할까요? [y/N] ' "$1" "$API_URL" >&2
  local answer
  read -r answer
  [ "$answer" = y ] || [ "$answer" = Y ] || die "취소했습니다"
}

link_create() {
  read -r SCN_USER_ID SCN_LINK_ID SCN_CODE < <(python3 "$SCENARIO_DIR/scenario.py" link --api "$API_URL" --name "$SCENARIO_USER") ||
    die "시나리오 링크를 만들지 못했습니다"
  [ -n "$SCN_CODE" ] || die "시나리오 링크를 만들지 못했습니다"
  log "시나리오 링크: /$SCN_CODE (link_id=$SCN_LINK_ID, user_id=$SCN_USER_ID)"
}

traffic_start() {
  python3 "$SCENARIO_DIR/scenario.py" traffic --api "$API_URL" --code "$SCN_CODE" \
    --link-id "$SCN_LINK_ID" --user-id "$SCN_USER_ID" --rps "$TRAFFIC_RPS" &
  TRAFFIC_PID=$!
  event TRAFFIC_START "초당 ${TRAFFIC_RPS}건 (리다이렉트 /$SCN_CODE + 통계)"
}

traffic_stop() {
  [ -n "$TRAFFIC_PID" ] || return 0
  kill "$TRAFFIC_PID" 2>/dev/null
  wait "$TRAFFIC_PID" 2>/dev/null
  TRAFFIC_PID=""
  event TRAFFIC_STOP
}

wait_alert() {
  local name=$1 at
  log "$name 알림을 기다립니다 (최대 ${ALERT_TIMEOUT}초)"
  if at=$(python3 "$SCENARIO_DIR/scenario.py" wait-alert --name "$name" --timeout "$ALERT_TIMEOUT"); then
    event ALERT_FIRING "$name (activeAt $at)"
  else
    event ALERT_TIMEOUT "$name 이 ${ALERT_TIMEOUT}초 안에 firing 되지 않음"
    return 1
  fi
}

wait_report() {
  local since=$1 at
  log "AI 분석 Discord 보고를 기다립니다 (최대 ${REPORT_TIMEOUT}초)"
  if at=$(python3 "$SCENARIO_DIR/scenario.py" wait-report --since "$since" --timeout "$REPORT_TIMEOUT"); then
    event REPORT_SENT "Discord 보고 ($at)"
  else
    event REPORT_TIMEOUT "${REPORT_TIMEOUT}초 안에 보고가 없음"
    return 1
  fi
}

# 시나리오 사용자가 만든 링크 · 클릭을 지운다. 운영 통계에 시나리오 트래픽이 남지 않게 한다.
cleanup_data() {
  local sql
  sql="DELETE FROM clicks WHERE url_id IN (SELECT u.id FROM urls u JOIN users s ON s.id = u.user_id WHERE s.username = '$SCENARIO_USER');
DELETE FROM urls WHERE user_id IN (SELECT id FROM users WHERE username = '$SCENARIO_USER');
DELETE FROM users WHERE username = '$SCENARIO_USER';"
  # shellcheck disable=SC2016  # $POSTGRES_* 는 db 컨테이너 안에서 펼친다
  if prod exec -T db sh -c 'psql -v ON_ERROR_STOP=1 -q -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<<"$sql"; then
    log "시나리오 데이터를 지웠습니다 (사용자 $SCENARIO_USER)"
  else
    log "경고: 시나리오 데이터를 지우지 못했습니다. 나중에 같은 스크립트를 다시 실행하거나 README 의 정리 SQL 을 실행하세요"
  fi
}

# 결과 파일(markdown)을 만든다. 알림 해결 · 보고가 늦게 오면 timeline.sh 로 다시 만들 수 있다.
finish() {
  local until out
  until=$(now_iso)
  out="${EVENTS%.events.tsv}.md"
  python3 "$SCENARIO_DIR/scenario.py" timeline --since "$STARTED_AT" --until "$until" \
    --events "$EVENTS" --deploy-dir "$DEPLOY_DIR" >"$out" 2>/dev/null || true
  log "결과: $out"
  log "알림 해결 · 늦은 보고까지 포함하려면 몇 분 뒤: $SCENARIO_DIR/timeline.sh $EVENTS"
}

# 복구 확인: /healthz 200 과 시나리오 링크 리다이렉트 302 가 0.3초 이내, 3번 연속
wait_recovered() {
  if python3 "$SCENARIO_DIR/scenario.py" wait-healthy --api "$API_URL" --code "$SCN_CODE" --timeout "${1:-300}"; then
    event RECOVERED "/healthz 200 · 리다이렉트 302 · 응답 0.3초 이내"
  else
    event RECOVERY_TIMEOUT "${1:-300}초 안에 정상 응답을 확인하지 못함"
  fi
}
