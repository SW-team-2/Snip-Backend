#!/usr/bin/env bash
# 실험 c3 — X-User-Id 위조로 남의 링크 조회 · 삭제 (#73)
#
#   피해자 VICTIMS 명(각 링크 LINKS_PER_VICTIM 개)과 공격자 1명을 만든다.
#   공격자가 X-User-Id 헤더를 자기 id 앞뒤 SCAN_SPAN 개로 바꿔 가며 남의 목록을 조회하고, 피해자 링크를 ATTACK_DELAY 초 간격으로 지운다.
#   (공격자는 피해자 id 를 모른다. id 가 순번이면 바로 옆 번호가 다른 사용자다. 해결 뒤에는 id 가 무작위라 옆 번호가 비어 있다)
#   → 짧은 시간에 삭제가 몰린다 → SnipChaosDeleteSpike (2분 평균 분당 10건 초과가 1분)
#   → AI 분석이 비정상 접근을 원인으로 보고, 배포 문제가 아니므로 롤백이 아니라 차단 · 조사를 권장해야 한다.
#
#   원인: 사용자 식별을 클라이언트가 보내는 숫자 id(X-User-Id)에만 의존한다. 인증이 아니다.
#   측정: 공격 성공률(지운 링크 / 피해자 링크), 조회된 사용자 수, 탐지까지 걸린 시간, 복원한 링크 수.
#   결과 파일 끝에 "c3 측정" 표가 붙는다. MODE=before / after 를 비교한다 (after: 새 사용자 id 무작위 발급 후, #73).
#
#   피해자가 아닌 사용자(예: c1 의 loadtest)는 조회만 하고 지우지 않는다.
#   끝나면 지워진 피해자 링크를 DB 에서 복원(soft delete 취소)한 뒤 실험 사용자 데이터를 지운다.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

VICTIMS="${VICTIMS:-5}"
LINKS_PER_VICTIM="${LINKS_PER_VICTIM:-10}"            # 기본 50개를 1초 간격 → 2분 평균 분당 약 25건 (경보 기준 10건)
ATTACK_DELAY="${ATTACK_DELAY:-1.0}"
SCAN_SPAN="${SCAN_SPAN:-20}"                          # 공격자 id 앞뒤로 훑을 id 수
WATCH_AFTER_ATTACK="${WATCH_AFTER_ATTACK:-120}"
C3_PY="$CHAOS_DIR/c3_spoof.py"

STATE=""
ATTACK_JSON=""
ATTACK_FROM=""
DETECTED=""
RESTORED=0
VICTIM_TOTAL=0

attack_summary() {
  python3 - "$ATTACK_JSON" <<'PY' 2>/dev/null || echo "결과 없음"
import json, sys
a = json.load(open(sys.argv[1]))
print(f"삭제 {a['deleted']}/{a['delete_tried']}, 조회된 사용자 {a['readable_users']}/{a['scanned']}, 응답 {a['statuses']}")
PY
}

victim_ids_sql() {
  python3 -c 'import json,sys; print(",".join(str(v["id"]) for v in json.load(open(sys.argv[1]))["victims"]))' "$STATE"
}

# 복구: 공격으로 지워진(soft delete) 피해자 링크의 deleted_at 을 되돌린다.
restore_links() {
  [ -n "$STATE" ] && [ -f "$STATE" ] && [ -n "$ATTACK_FROM" ] || return 0
  local ids n
  ids=$(victim_ids_sql)
  [ -n "$ids" ] || return 0
  n=$(db_psql <<<"WITH r AS (UPDATE urls SET deleted_at = NULL WHERE user_id IN ($ids) AND deleted_at IS NOT NULL RETURNING id) SELECT count(*) FROM r;") || {
    log "경고: 링크 복원 실패"; return 0; }
  [ "${n:-0}" -gt 0 ] || return 0
  RESTORED=$((RESTORED + n))
  event RESTORED_LINKS "피해자 링크 ${n}개 복원 (deleted_at 되돌림)"
}

restore() {
  local rc=$? out left total
  set +e
  traffic_stop
  restore_links
  if [ -n "$STATE" ] && [ -f "$STATE" ]; then
    read -r left total < <(python3 "$C3_PY" verify --api "$API_URL" --state "$STATE")
    event VERIFY "복원 뒤 피해자 링크 ${left:-?}/${total:-?}"
  fi
  cleanup_data
  if [ -n "$EVENTS" ]; then
    out="${EVENTS%.events.tsv}.measure.md"   # finish 가 결과 끝에 붙인다 (timeline.sh 로 다시 만들어도 남음)
    python3 - "$ATTACK_JSON" "$VICTIM_TOTAL" "$ATTACK_FROM" "$DETECTED" "$RESTORED" >"$out" <<'PY'
import json, sys
path, total, start, detected, restored = sys.argv[1:6]
try:
    a = json.load(open(path))
except (OSError, ValueError):
    a = {}
total = int(total or 0)
deleted = a.get("deleted", 0)
rate = f"{100 * deleted / total:.0f}%" if total else "-"
def span(a_, b_):
    if not (a_ and b_):
        return "-"
    sec = int(float(b_) - float(a_))
    sign = "-" if sec < 0 else ""
    sec = abs(sec)
    return f"{sign}{sec // 60}분 {sec % 60}초"
took = span(start, detected)
after_last = span(a.get("last_delete"), detected)
print("\n## c3 측정\n")
print("| 공격 성공률 (지운 / 피해자 링크) | 조회된 사용자 / 훑은 id | 본 링크 수 | 삭제 거부 | 탐지까지 | 마지막 삭제 뒤 탐지까지 | 복원한 링크 | 응답 코드 |")
print("|---|---|---|---|---|---|---|---|")
print(f"| {deleted}/{total} ({rate}) | {a.get('readable_users', '-')}/{a.get('scanned', '-')} | {a.get('links_seen', '-')} "
      f"| {a.get('delete_rejected', '-')} | {took} | {after_last} | {restored} | {a.get('statuses', {})} |")
print("\n탐지까지: 공격 시작부터 SnipChaosDeleteSpike 가 firing 상태로 확인된 시각까지.")
print("마지막 삭제 뒤 탐지까지: 피해자 링크를 마지막으로 지운 뒤 경보가 확인될 때까지 (음수면 공격 도중 탐지).")
PY
    finish
  fi
  exit "$rc"
}

main() {
  [ -f "$C3_PY" ] || die "c3_spoof.py 가 없습니다: $C3_PY"
  preflight
  confirm "실험 c3: snip-chaos 에 시험 사용자 $((VICTIMS + 1))명을 만들고, X-User-Id 위조로 피해자 링크 $((VICTIMS * LINKS_PER_VICTIM))개를 지웁니다 (끝나면 복원 후 삭제)."

  begin c3-user-spoof
  trap restore EXIT
  trap 'exit 130' INT TERM

  STATE="${EVENTS%.events.tsv}.state.json"
  ATTACK_JSON="${EVENTS%.events.tsv}.attack.json"
  # SCN_* 는 lib.sh 의 traffic_start 가 쓴다
  # shellcheck disable=SC2034
  read -r SCN_USER_ID SCN_LINK_ID SCN_CODE VICTIM_TOTAL < <(python3 "$C3_PY" setup --api "$API_URL" \
    --prefix "$CHAOS_RUN_USER" --victims "$VICTIMS" --links "$LINKS_PER_VICTIM" --state "$STATE") ||
    die "시험 사용자를 만들지 못했습니다"
  [ -n "$SCN_CODE" ] || die "시험 사용자를 만들지 못했습니다"
  event SETUP "공격자 id=$SCN_USER_ID, 피해자 ${VICTIMS}명 · 링크 ${VICTIM_TOTAL}개 (id $(victim_ids_sql))"

  traffic_start
  log "정상 트래픽 ${BASELINE_SECONDS}초"
  sleep "$BASELINE_SECONDS"

  ATTACK_FROM=$(date +%s.%N)
  event FAULT "공격 시작: X-User-Id 위조로 조회 · 삭제 (간격 ${ATTACK_DELAY}초, 공격자 id 앞뒤 ${SCAN_SPAN}개)"
  local fault_at
  fault_at=$(now_iso)
  python3 "$C3_PY" attack --api "$API_URL" --state "$STATE" --span "$SCAN_SPAN" --delay "$ATTACK_DELAY" >"$ATTACK_JSON" &
  local attack_pid=$!

  local at
  if at=$(python3 "$SCENARIO_PY" wait-alert --name SnipChaosDeleteSpike --timeout "$ALERT_TIMEOUT" --since "$fault_at"); then
    DETECTED=$(date +%s.%N)
    event ALERT_FIRING "SnipChaosDeleteSpike (activeAt $at)"
    wait_report "$fault_at" || true
  else
    event ALERT_TIMEOUT "SnipChaosDeleteSpike 가 ${ALERT_TIMEOUT}초 안에 firing 되지 않음"
  fi
  wait "$attack_pid" || true
  event ATTACK_DONE "$(attack_summary)"

  restore_links
  log "알림 해결 보고가 오도록 ${WATCH_AFTER_ATTACK}초 더 지켜봅니다"
  sleep "$WATCH_AFTER_ATTACK"
}

main "$@"
