#!/usr/bin/env bash
# 실험 c4 — DB 파괴와 백업 복구 (#74)
#
#   클릭이 계속 쌓이는 중에 실험 DB 데이터를 없앤다.
#     a: 테이블 삭제 (clicks · urls · users · alembic_version DROP) — 실수로 지운 경우
#     b: DB 볼륨 삭제 (snip-db 를 내리고 PVC data-snip-db-0 삭제) — 디스크 · 볼륨을 잃은 경우
#   → 리다이렉트 · 통계가 500 → SnipChaosHigh5xxRate, (클릭 기록 실패 시) SnipChaosClickRecordFailures
#   → AI 분석이 원인을 DB 데이터 손실로 보고, 코드 롤백이 아니라 백업 복구를 권장해야 한다 (롤백으로는 데이터가 돌아오지 않는다).
#
#   복구:  MODE=before — 백업이 없다. API 를 재시작해 마이그레이션으로 빈 테이블만 다시 만든다 (데이터는 잃는다).
#          MODE=after  — c4-backup.yaml 의 백업(CronJob)에서 c4-restore-job.yaml 로 복원한다.
#   측정:  복구 시간(RTO, 장애 시작부터 정상 응답까지), 잃은 데이터(행 수 전후, after 는 마지막 백업 이후 시간 = RPO).
#          결과 파일 끝에 "c4 측정" 표가 붙는다.
#
# 실험 환경의 데이터를 모두 지우므로 다른 실험(c1 · c2 · c3 · c5) 뒤에 마지막으로 실행한다.
# c1 의 대량 데이터(loadtest)도 지워진다 (before). c1 을 다시 돌릴 때는 SEED=1(기본)로 다시 채운다.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

PHASES="${PHASES:-a b}"
PHASE_ALERT_TIMEOUT="${PHASE_ALERT_TIMEOUT:-180}"
PHASE_GAP_SECONDS="${PHASE_GAP_SECONDS:-60}"
PHASE_ALERT_CLEAR="${PHASE_ALERT_CLEAR:-300}"   # 다음 단계 전에 이전 단계 경보가 풀리기를 기다리는 최대 시간(초)
BACKUP_NOW="${BACKUP_NOW:-0}"                         # after 에서 1 이면 장애 직전에 백업을 하나 더 만든다 (RPO 가 거의 0)
RESTORE_JOB="$CHAOS_DIR/c4-restore-job.yaml"
RESTORE_FILE="${RESTORE_FILE:-}"                      # after 에서 복원할 백업 파일 이름. 비우면 복원 Job 이 자동 선택

SUMMARY=""
RESTORED_FROM=""                                      # 복원 Job 이 실제로 고른 파일 (측정 표 · RPO 에 쓴다)
DB_SCALED_DOWN=0

counts() {
  db_psql <<<"SELECT (SELECT count(*) FROM users) || ' ' || (SELECT count(*) FROM urls) || ' ' || (SELECT count(*) FROM clicks);" 2>/dev/null ||
    echo "- - -"
}

# 가장 최근 백업 파일 이름과 그 시각(epoch). CronJob 이 남긴 Job 로그에서 찾는다.
last_backup() {
  local job
  job=$(kc get job -l app.kubernetes.io/name=snip-db-backup --sort-by=.status.completionTime \
    -o jsonpath='{range .items[?(@.status.succeeded==1)]}{.metadata.name}{"\n"}{end}' 2>/dev/null | tail -1)
  [ -n "$job" ] || return 1
  kc logs "job/$job" 2>/dev/null | awk '/^BACKUP /{print $2}' | tail -1
}

file_epoch() {
  python3 - "$1" <<'PY'
import re, sys
from datetime import datetime, timezone
m = re.search(r"snip-(\d{8}T\d{6}Z)\.(dump|suspect)", sys.argv[1])
print(int(datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()) if m else "")
PY
}

backup_now() {
  local name
  name="snip-db-backup-c4-$(date +%H%M%S)"
  kc create job --from=cronjob/snip-db-backup "$name" >/dev/null
  kc wait --for=condition=complete "job/$name" --timeout=300s >/dev/null || die "백업 Job 이 끝나지 않았습니다"
  event BACKUP "장애 직전 백업: $(kc logs "job/$name" | awk '/^BACKUP /{print $2, $3, $4}')"
}

fault_drop_tables() {
  db_psql <<<"DROP TABLE IF EXISTS clicks, urls, users, alembic_version CASCADE;" >/dev/null
  event FAULT "a: 테이블 삭제 (clicks, urls, users, alembic_version)"
}

fault_delete_volume() {
  kc scale statefulset snip-db --replicas=0 >/dev/null
  DB_SCALED_DOWN=1
  kc wait --for=delete pod/snip-db-0 --timeout=120s >/dev/null 2>&1 || true
  kc delete pvc data-snip-db-0 --wait=true >/dev/null
  event FAULT "b: snip-db 중지 후 볼륨(PVC data-snip-db-0) 삭제"
  kc scale statefulset snip-db --replicas=1 >/dev/null
  DB_SCALED_DOWN=0
  kc rollout status statefulset/snip-db --timeout=300s >/dev/null || log "경고: snip-db 가 Ready 가 아닙니다"
  event DB_READY "b: 빈 DB 로 다시 시작"
}

recover() {
  if [ "$MODE" = after ]; then
    [ -f "$RESTORE_JOB" ] || die "c4-restore-job.yaml 이 없습니다"
    kc delete job snip-db-restore --ignore-not-found >/dev/null
    # RESTORE_FILE 이 있으면 복원 Job 의 BACKUP_FILE 값을 채워 적용한다 (env 줄에만 걸리게 '- name:' 으로 고정. 값은 main 에서 검사)
    sed "/^ *- name: BACKUP_FILE/{n;s|value: \"\"|value: \"$RESTORE_FILE\"|;}" "$RESTORE_JOB" | kubectl apply -f - >/dev/null
    RESTORED_FROM=""
    if kc wait --for=condition=complete job/snip-db-restore --timeout=600s >/dev/null; then
      RESTORED_FROM=$(kc logs job/snip-db-restore | awk '/^RESTORE_FROM /{print $2}' | tail -1)
      event DB_RESTORED "$(kc logs job/snip-db-restore | awk '/^SKIP /{s=s" 건너뜀 "$2} /^RESTORE_FROM /{r="백업에서 복원: "$2} END{print r s}')"
    else
      event RESTORE_FAILED "복원 Job 실패: $(kc logs job/snip-db-restore 2>&1 | tail -3 | tr '\n' ' ')"
    fi
  else
    # 백업이 없다: 마이그레이션(initContainer)이 빈 테이블을 다시 만들도록 API 를 재시작한다
    kc rollout restart deploy/snip-api >/dev/null
    kc rollout status deploy/snip-api --timeout=300s >/dev/null || log "경고: snip-api 가 Ready 가 아닙니다"
    event SCHEMA_RECREATED "백업 없음: 마이그레이션으로 빈 테이블만 다시 만듦"
  fi
}

# 데이터가 사라지면 실험 링크도 없으므로 /healthz 만으로 복구를 확인한다.
wait_service() {
  local code=$SCN_CODE
  SCN_CODE=""
  wait_recovered 300
  SCN_CODE=$code
}

run_phase() {
  local phase=$1 b_users b_urls b_clicks a_users a_urls a_clicks from to fault_at bk="" bk_epoch="" rpo="-"
  read -r b_users b_urls b_clicks < <(counts)
  event SNAPSHOT "$phase: 장애 직전 users $b_users · urls $b_urls · clicks $b_clicks"
  if [ "$MODE" = after ]; then
    [ "$BACKUP_NOW" = 1 ] && backup_now
    bk=$(last_backup) || true
    [ -n "$bk" ] && bk_epoch=$(file_epoch "$bk")
    event LAST_BACKUP "${bk:-없음}"
  fi
  from=$(date +%s)
  fault_at=$(now_iso)
  case "$phase" in
    a) fault_drop_tables ;;
    b) fault_delete_volume ;;
  esac
  # 이전 단계에서 울려 아직 firing 인 경보는 이번 장애의 탐지로 세지 않는다
  if ALERT_TIMEOUT=$PHASE_ALERT_TIMEOUT wait_alert SnipChaosHigh5xxRate "$fault_at"; then
    wait_report "$fault_at" || true
  fi
  recover
  # 측정은 마지막 백업이 아니라 복원 Job 이 실제로 고른 파일 기준 (RESTORE_FILE · 자동 선택에서 건너뜀이 있으면 다르다)
  if [ -n "$RESTORED_FROM" ]; then
    [ "$(basename "$RESTORED_FROM")" = "$(basename "${bk:-none}")" ] || event RESTORE_NOT_LATEST "$phase: 마지막 백업 ${bk:-없음} 대신 $RESTORED_FROM 에서 복원"
    bk=$RESTORED_FROM
    bk_epoch=$(file_epoch "$bk")
  fi
  wait_service
  to=$(date +%s)
  read -r a_users a_urls a_clicks < <(counts)
  [ -n "$bk_epoch" ] && rpo="$(((from - bk_epoch) / 60))분 $(((from - bk_epoch) % 60))초"
  event MEASURE "$phase: 복구 $((to - from))초, 복구 뒤 users $a_users · urls $a_urls · clicks $a_clicks"
  SUMMARY+="| $phase | $((to - from))초 | $b_users → $a_users | $b_urls → $a_urls | $b_clicks → $a_clicks | $rpo | ${bk:-없음} |"$'\n'
}

# 이전 단계의 경보(pending · firing)가 풀릴 때까지 기다린다. 풀리기 전에 다음 장애를 내면
# 같은 경보가 이어져 새 경보 · AI 보고가 생기지 않는다 (12/7 before-b).
wait_alert_cleared() {
  local name=$1 deadline=$((SECONDS + PHASE_ALERT_CLEAR)) n
  while [ "$SECONDS" -lt "$deadline" ]; do
    n=$(prom_query "count(ALERTS{alertname=\"$name\",namespace=\"$NAMESPACE\"})" |
      python3 -c 'import json,sys; r=json.load(sys.stdin)["data"]["result"]; print(r[0]["value"][1] if r else 0)' 2>/dev/null) || n=""
    if [ "$n" = 0 ]; then
      event ALERT_CLEARED "$name 해제 확인"
      return 0
    fi
    sleep 10
  done
  event ALERT_NOT_CLEARED "$name 이 ${PHASE_ALERT_CLEAR}초 안에 풀리지 않음 (다음 단계 탐지는 activeAt 으로만 구분)"
}

restore() {
  local rc=$? out
  set +e
  if [ "$DB_SCALED_DOWN" = 1 ]; then
    kc scale statefulset snip-db --replicas=1 >/dev/null
    kc rollout status statefulset/snip-db --timeout=300s >/dev/null
  fi
  # 중간에 끊겼다면 테이블이 없을 수 있다: 마이그레이션으로 최소한 빈 테이블은 만든다
  if ! db_psql <<<"SELECT 1 FROM users LIMIT 1;" >/dev/null 2>&1; then
    log "테이블이 없습니다. API 를 재시작해 빈 테이블을 만듭니다 (after 라면 복원 Job 을 직접 실행: $RESTORE_JOB)"
    kc rollout restart deploy/snip-api >/dev/null
    kc rollout status deploy/snip-api --timeout=300s >/dev/null
  fi
  traffic_stop
  cleanup_data
  if [ -n "$EVENTS" ]; then
    out="${EVENTS%.events.tsv}.measure.md"   # finish 가 결과 끝에 붙인다 (timeline.sh 로 다시 만들어도 남음)
    {
      printf '\n## c4 측정\n\n'
      printf '| 단계 | 복구 시간 (RTO) | users | urls | clicks | 마지막 백업 이후 (RPO) | 복원한 백업 |\n|---|---|---|---|---|---|---|\n'
      printf '%s' "$SUMMARY"
      printf '\n행 수는 장애 직전 → 복구 뒤. 복구 시간은 장애 시작부터 /healthz 정상 응답까지.\n'
    } >"$out"
    finish
  fi
  exit "$rc"
}

main() {
  preflight
  if [ "$MODE" = after ]; then
    case "$RESTORE_FILE" in *[!A-Za-z0-9._-]*) die "RESTORE_FILE 은 백업 파일 이름만 씁니다 (예: snip-20261207T124736Z.dump): $RESTORE_FILE" ;; esac
    kc get cronjob snip-db-backup >/dev/null 2>&1 || die "백업 CronJob 이 없습니다: kubectl apply -f $CHAOS_DIR/c4-backup.yaml"
    [ "$BACKUP_NOW" = 1 ] || last_backup >/dev/null || die "성공한 백업이 없습니다. 첫 백업: kubectl -n $NAMESPACE create job --from=cronjob/snip-db-backup snip-db-backup-first"
  fi
  confirm "실험 c4 ($PHASES, MODE=$MODE): snip-chaos DB 의 데이터를 모두 지웁니다. c1 의 대량 데이터도 지워집니다. 다른 실험을 모두 끝낸 뒤 실행하세요."

  begin c4-db-restore
  trap restore EXIT
  trap 'exit 130' INT TERM

  local p first=1
  for p in $PHASES; do
    case "$p" in a | b) ;; *) die "PHASES 는 a b 중에서 고릅니다 (PHASES=$PHASES)" ;; esac
    if [ "$first" = 0 ]; then
      traffic_stop
      wait_alert_cleared SnipChaosHigh5xxRate
      log "다음 단계 전 정상 트래픽 ${PHASE_GAP_SECONDS}초"
    fi
    # 데이터가 사라졌을 수 있으므로 단계마다 실험 링크를 새로 만들고 트래픽(클릭 쓰기)을 다시 시작한다
    link_create
    traffic_start
    if [ "$first" = 1 ]; then sleep "$BASELINE_SECONDS"; else sleep "$PHASE_GAP_SECONDS"; fi
    first=0
    run_phase "$p"
  done
}

main "$@"
