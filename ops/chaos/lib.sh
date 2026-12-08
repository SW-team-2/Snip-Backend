# 장애 실험 공통 함수 (#70, #81). c*.sh 가 source 한다. 직접 실행하지 않는다.
# 형식은 ops/scenarios(#31)를 따른다. HTTP · Prometheus · 에이전트 조회와 결과 정리는
# ops/scenarios/scenario.py 를 그대로 쓴다 (같은 도우미를 두 벌 두지 않는다).
# 대상은 실험 전용 namespace(snip-chaos)뿐이다. dev · prod 에서는 시작하지 않는다.
# shellcheck shell=bash

CHAOS_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCENARIO_PY="${SCENARIO_PY:-$CHAOS_DIR/../scenarios/scenario.py}"
NAMESPACE="${NAMESPACE:-snip-chaos}"                  # 바꿀 수 있지만 guard_target 이 snip-chaos 만 허용한다
API_URL="${API_URL:-http://localhost:5005}"           # 실험 API (overlays/chaos NodePort, #76 수집 주소)
RESULTS_DIR="${RESULTS_DIR:-$HOME/snip-chaos-results}"
CHAOS_USER="${CHAOS_USER:-ops-chaos}"                 # 실험 사용자 이름의 앞부분. 실행마다 "-<실행 ID>" 를 붙여 쓰고, 끝나면 그 실행분만 지운다
CHAOS_LOCK="${CHAOS_LOCK:-$HOME/.snip-chaos.lock}"    # 실험은 한 번에 하나 (#134). RESULTS_DIR 을 바꿔도 같은 파일을 쓴다
MODE="${MODE:-before}"                                # before: 해결 전 / after: 해결 후 (같은 조건으로 두 번 실행해 비교)
TRAFFIC_RPS="${TRAFFIC_RPS:-2}"                       # 알림 규칙은 분당 3건 이상일 때만 판단한다
ALERT_TIMEOUT="${ALERT_TIMEOUT:-600}"                 # 알림이 firing 될 때까지 기다리는 최대 초
REPORT_TIMEOUT="${REPORT_TIMEOUT:-300}"               # firing 뒤 Discord 보고까지 기다리는 최대 초
BASELINE_SECONDS="${BASELINE_SECONDS:-60}"            # 장애 전에 정상 트래픽을 흘리는 시간
CHAOS_LABEL="snip.ops/purpose=chaos"                  # overlays/chaos/namespace.yaml 의 라벨
K6_PREFIX=snip-chaos-k6                               # k6 컨테이너 이름은 $K6_PREFIX-<실행 ID> (c1 · c5). cleanup.sh 가 남은 것을 모두 지운다

STARTED_AT=""
EVENTS=""
RUN_ID=""                                             # begin 이 정한다. 예: c3b07141043 (시나리오 · MODE 첫 글자 · UTC 일시분초)
CHAOS_RUN_USER=""                                     # 이번 실행의 실험 사용자 접두어: $CHAOS_USER-$RUN_ID
LOCK_FD=""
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

kc() { kubectl -n "$NAMESPACE" "$@"; }

# 실험 대상이 snip-chaos 인지 두 번 확인한다: 이름과 namespace 라벨. API 주소도 dev · prod 포트가 아니어야 한다.
guard_target() {
  [ "$NAMESPACE" = snip-chaos ] || die "실험은 snip-chaos 에서만 합니다 (NAMESPACE=$NAMESPACE)"
  # 이름과 라벨 선택자(-l)를 함께 주면 kubectl 이 거부한다(#105). 라벨 값을 직접 읽어 비교한다.
  [ "$(kubectl get ns "$NAMESPACE" -o jsonpath='{.metadata.labels.snip\.ops/purpose}' 2>/dev/null)" = "${CHAOS_LABEL#*=}" ] ||
    die "namespace $NAMESPACE 가 없거나 라벨 $CHAOS_LABEL 이 없습니다 (kubectl apply -k ops/k8s/app/overlays/chaos)"
  case "$API_URL" in
    *:8000* | *:8080* | *:8081* | *:8888*) die "API_URL 이 운영 · 개발 포트입니다: $API_URL" ;;
  esac
}

# 실험은 한 번에 하나만 (#134). 다른 실험 · cleanup.sh · set-image.sh 가 잡고 있으면 기다리지 않고 바로 멈춘다.
# 잠금은 열린 파일(fd)에 걸리므로 스크립트가 어떻게 끝나든 풀린다. 다만 이 fd 를 물려받은 자식
# (백그라운드 트래픽 · 공격)이 남아 있으면 잠금도 남는다 — 실험 환경에 요청이 계속 가는 중이라는 뜻이다.
chaos_lock() {
  local holder
  command -v flock >/dev/null || die "flock 이 없습니다 (util-linux)"
  exec {LOCK_FD}>>"$CHAOS_LOCK" || die "잠금 파일을 열지 못했습니다: $CHAOS_LOCK"
  if ! flock -n "$LOCK_FD"; then
    holder=$(cat "$CHAOS_LOCK" 2>/dev/null)
    die "다른 실험이 실행 중입니다: ${holder:-알 수 없음}. 끝난 뒤 다시 실행하세요 (잡고 있는 프로세스: fuser -v $CHAOS_LOCK)"
  fi
  printf '%s (pid %s, %s, %s 부터)\n' "$1" "$$" "$(id -un)" "$(now_iso)" >"$CHAOS_LOCK"
}

begin() {
  local name=$1 ts
  case "$MODE" in before | after) ;; *) die "MODE 는 before 또는 after 입니다 (MODE=$MODE)" ;; esac
  STARTED_AT=$(now_iso)
  ts=$(date -u +%Y%m%dT%H%M%SZ)
  # 사용자 이름은 30자까지다(users.username). c3 가 뒤에 붙이는 "-attacker" · "-victim01"(9자)까지 들어가야 한다.
  RUN_ID="${name%%-*}${MODE:0:1}${ts:6:2}${ts:9:6}"
  CHAOS_RUN_USER="$CHAOS_USER-$RUN_ID"
  [ "${#CHAOS_RUN_USER}" -le 21 ] || die "CHAOS_USER 가 너무 깁니다: $CHAOS_RUN_USER (실행 ID 포함 21자 이하)"
  mkdir -p "$RESULTS_DIR"
  EVENTS="$RESULTS_DIR/${name}-${MODE}-${ts}.events.tsv"
  : >"$EVENTS"
  event START "MODE=$MODE run=$RUN_ID image=$(api_image)"
}

# 이전 실행이 남긴 k6 컨테이너 이름들 (없으면 빈 값)
k6_leftovers() { docker ps -a --filter "name=^$K6_PREFIX" --format '{{.Names}}' 2>/dev/null | tr '\n' ' '; }

api_image() { kc get deploy snip-api -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null; }

prom_query() {
  docker exec snip-prometheus wget -qO- "http://localhost:9090/api/v1/query?query=$(python3 -c 'import sys,urllib.parse; print(urllib.parse.quote(sys.argv[1]))' "$1")"
}

preflight() {
  local c
  chaos_lock "$(basename "$0") MODE=$MODE"
  for c in kubectl docker python3; do command -v "$c" >/dev/null || die "$c 가 없습니다"; done
  [ -f "$SCENARIO_PY" ] || die "ops/scenarios/scenario.py 가 없습니다: $SCENARIO_PY (저장소의 ops/ 를 함께 복사)"
  guard_target
  kc rollout status deploy/snip-api --timeout=120s >/dev/null || die "snip-api 가 준비되지 않았습니다"
  kc rollout status statefulset/snip-db --timeout=120s >/dev/null || die "snip-db 가 준비되지 않았습니다"
  for c in snip-prometheus snip-alertmanager; do
    [ "$(docker inspect -f '{{.State.Running}}' "$c" 2>/dev/null)" = true ] || die "$c 가 실행 중이 아닙니다"
  done
  if [ "$(docker inspect -f '{{.State.Running}}' snip-ops-agent 2>/dev/null)" != true ]; then
    log "경고: snip-ops-agent 가 없습니다. 알림은 Discord 안전망으로만 가고 AI 분석은 기록되지 않습니다"
  fi
  # 실험 API 를 Prometheus 가 수집하지 않으면 경보가 울리지 않는다 (#76 수집 대상 snip-chaos-api)
  prom_query 'up{job="snip-chaos-api"}' | grep -q '"value":\[[0-9.]*,"1"\]' ||
    die "Prometheus 가 실험 API(job=snip-chaos-api)를 수집하지 않습니다. 모니터링 설정(#76) 반영을 확인하세요"
  # 이미 울리고 있는 알림이 있으면 결과가 섞인다. IGNORE_FIRING 에 적은 알림 이름(공백 구분)은 무시한다.
  local firing
  firing=$(docker exec snip-prometheus wget -qO- 'http://localhost:9090/api/v1/alerts' |
    IGNORE="${IGNORE_FIRING:-}" python3 -c 'import json,os,sys; skip=set(os.environ["IGNORE"].split()); print(" ".join(a["labels"]["alertname"] for a in json.load(sys.stdin)["data"]["alerts"] if a["state"]=="firing" and a["labels"]["alertname"] not in skip))')
  [ -z "$firing" ] || die "이미 firing 중인 알림이 있습니다: $firing (해결된 뒤 실행)"
}

confirm() {
  [ "${YES:-}" = 1 ] && return 0
  printf '\n%s\n실험 환경(%s, %s)에 장애를 만듭니다. 팀에 공지했나요? 계속할까요? [y/N] ' "$1" "$NAMESPACE" "$API_URL" >&2
  local answer
  read -r answer
  [ "$answer" = y ] || [ "$answer" = Y ] || die "취소했습니다"
}

# 실험 사용자와 링크. 사용자 이름은 CHAOS_RUN_USER(이번 실행)로 시작해야 cleanup_data 가 지운다.
link_create() {
  local name=${1:-$CHAOS_RUN_USER}
  [ -n "$name" ] || die "link_create 는 begin 다음에 부릅니다 (실험 사용자 이름이 없음)"
  read -r SCN_USER_ID SCN_LINK_ID SCN_CODE < <(python3 "$SCENARIO_PY" link --api "$API_URL" --name "$name") ||
    die "실험 링크를 만들지 못했습니다"
  [ -n "$SCN_CODE" ] || die "실험 링크를 만들지 못했습니다"
  log "실험 링크: /$SCN_CODE (link_id=$SCN_LINK_ID, user_id=$SCN_USER_ID)"
}

traffic_start() {
  python3 "$SCENARIO_PY" traffic --api "$API_URL" --code "$SCN_CODE" \
    --link-id "$SCN_LINK_ID" --user-id "$SCN_USER_ID" --rps "$TRAFFIC_RPS" &
  TRAFFIC_PID=$!
  event TRAFFIC_START "초당 ${TRAFFIC_RPS}건 (리다이렉트 /$SCN_CODE + 통계)"
}

traffic_stop() {
  [ -n "$TRAFFIC_PID" ] || return 0
  kill "$TRAFFIC_PID" 2>/dev/null || true
  # kill 한 프로세스의 wait 는 143 을 돌려준다. set -e 로 스크립트가 끝나지 않게 한다 (c4 단계 사이)
  wait "$TRAFFIC_PID" 2>/dev/null || true
  TRAFFIC_PID=""
  event TRAFFIC_STOP
}

# wait_alert 알림 [since]: since(UTC ISO) 를 주면 그 뒤에 시작된(activeAt) 알림만 인정한다.
# 이전 단계에서 울려 아직 firing 인 알림을 새 장애의 탐지로 세지 않기 위해서다.
wait_alert() {
  local name=$1 since=${2:-} at
  local since_arg=()
  [ -n "$since" ] && since_arg=(--since "$since")
  log "$name 알림을 기다립니다 (최대 ${ALERT_TIMEOUT}초${since:+, $since 이후 시작된 것만})"
  if at=$(python3 "$SCENARIO_PY" wait-alert --name "$name" --timeout "$ALERT_TIMEOUT" "${since_arg[@]}"); then
    event ALERT_FIRING "$name (activeAt $at)"
  else
    event ALERT_TIMEOUT "$name 이 ${ALERT_TIMEOUT}초 안에 firing 되지 않음"
    return 1
  fi
}

wait_report() {
  local since=$1 at
  log "AI 분석 Discord 보고를 기다립니다 (최대 ${REPORT_TIMEOUT}초)"
  if at=$(python3 "$SCENARIO_PY" wait-report --since "$since" --timeout "$REPORT_TIMEOUT"); then
    event REPORT_SENT "Discord 보고 ($at)"
  else
    event REPORT_TIMEOUT "${REPORT_TIMEOUT}초 안에 보고가 없음"
    return 1
  fi
}

# 복구 확인: /healthz 200 과 실험 링크 리다이렉트 302 가 0.3초 이내, 3번 연속
wait_recovered() {
  if python3 "$SCENARIO_PY" wait-healthy --api "$API_URL" --code "$SCN_CODE" --timeout "${1:-300}"; then
    event RECOVERED "/healthz 200 · 리다이렉트 302 · 응답 0.3초 이내"
  else
    event RECOVERY_TIMEOUT "${1:-300}초 안에 정상 응답을 확인하지 못함"
  fi
}

# 실험 DB 에 SQL 실행 (표준 입력). $POSTGRES_* 는 db 컨테이너 안에서 펼친다.
db_psql() {
  # shellcheck disable=SC2016
  kc exec -i snip-db-0 -c snip-db -- sh -c 'psql -v ON_ERROR_STOP=1 -q -At -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
}

# 실험 사용자의 링크 · 클릭 · 사용자를 지운다.
#   cleanup_data      이번 실행분만 (CHAOS_RUN_USER 로 시작하는 이름). 실험 스크립트가 끝날 때.
#   cleanup_data all  모든 실행분 (CHAOS_USER 로 시작하는 이름). cleanup.sh 가 잠금을 잡은 뒤에만.
cleanup_data() {
  local sql prefix=$CHAOS_RUN_USER
  [ "${1:-}" = all ] && prefix=$CHAOS_USER
  if [ -z "$prefix" ]; then
    log "실험 사용자가 없어 지울 데이터가 없습니다 (begin 전에 끝남)"
    return 0
  fi
  # 클릭은 응답 뒤 백그라운드로 기록되어, 지우는 사이 새 클릭이 들어오면 urls 삭제가 FK 오류로 실패한다.
  # clicks 쓰기를 잠그고 한 트랜잭션으로 지운다 (읽기는 막지 않는다).
  sql="BEGIN;
LOCK TABLE clicks IN EXCLUSIVE MODE;
DELETE FROM clicks WHERE url_id IN (SELECT u.id FROM urls u JOIN users s ON s.id = u.user_id WHERE s.username LIKE '${prefix}%');
DELETE FROM urls WHERE user_id IN (SELECT id FROM users WHERE username LIKE '${prefix}%');
DELETE FROM users WHERE username LIKE '${prefix}%';
COMMIT;"
  if db_psql <<<"$sql"; then
    log "실험 데이터를 지웠습니다 (사용자 ${prefix}*)"
  else
    log "경고: 실험 데이터를 지우지 못했습니다. ./cleanup.sh 를 실행하세요"
  fi
}

# 결과 파일(markdown)을 만든다. 맨 위에 실행 정보(MODE, 이미지)를 두고 #31 과 같은 타임라인을 붙인다.
# 알림 해결 · 보고가 늦게 오면 timeline.sh 로 다시 만들 수 있다.
# 실험별 측정표는 <결과>.measure.md 에 따로 쓰고 여기서 끝에 붙인다. timeline.sh 로 다시 만들어도 측정표가 남는다.
finish() {
  local until out
  until=$(now_iso)
  out="${EVENTS%.events.tsv}.md"
  {
    printf '# %s\n\n' "$(basename "${EVENTS%.events.tsv}")"
    printf -- '- MODE: %s\n- 실행 ID: %s (실험 사용자 %s*)\n- namespace: %s\n- API: %s\n- 이미지: %s\n\n' \
      "$MODE" "${RUN_ID:--}" "${CHAOS_RUN_USER:--}" "$NAMESPACE" "$API_URL" "$(api_image)"
    # deploy-history 는 운영 배포 이력이라 실험 결과에는 쓰지 않는다 (없는 폴더를 넘긴다)
    python3 "$SCENARIO_PY" timeline --since "$STARTED_AT" --until "$until" \
      --events "$EVENTS" --deploy-dir "$RESULTS_DIR/.no-deploy-history" 2>/dev/null || true
    [ -f "${EVENTS%.events.tsv}.measure.md" ] && cat "${EVENTS%.events.tsv}.measure.md"
  } >"$out"
  log "결과: $out"
  log "알림 해결 · 늦은 보고까지 포함하려면 몇 분 뒤: MODE=$MODE $CHAOS_DIR/timeline.sh $EVENTS"
}
