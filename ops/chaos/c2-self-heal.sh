#!/usr/bin/env bash
# 실험 c2 — k8s 자가 복구 (#72)
#
#   a: snip-api Pod 하나를 강제 삭제 → Deployment 가 새 Pod 를 만들고 Ready 가 될 때까지 응답이 끊기는 시간
#   b: snip-db Pod 를 강제 삭제 → StatefulSet 이 DB 를 다시 띄운 뒤 API 가 끊긴 연결을 다시 잡는지
#   c: snip-api 메모리 상한을 MEM_LIMIT 로 낮추고 부하 → 메모리 초과 종료(OOMKilled), 재시작 횟수, 반복 재시작 여부
#
#   울리는 알림: a SnipChaosApiDown (복구가 30초보다 빠르면 안 울릴 수 있다 — 그 자체가 결과)
#               b SnipChaosHigh5xxRate
#               c SnipChaosOOMKilled, SnipChaosPodRestarting (kube-state-metrics 수집 필요, #85)
#   Pod 강제 삭제는 새 Pod 를 만드는 것이라 재시작 횟수가 오르지 않는다. a · b 에서 PodRestarting 은 울리지 않는 게 정상이다.
#
#   기대하는 AI 판단: a · b 는 자동 복구 → observe, c 는 메모리 상한 초과 → 상한 조정 권장. 어느 경우도 롤백 권장이 아니어야 한다.
#
#   측정은 실험 스크립트가 직접 한다: 0.5초마다 실험 링크를 요청해(probe) 응답이 끊긴 시간과 실패 비율을 잰다.
#   결과 파일 끝에 "c2 측정" 표가 붙는다. MODE=before / after 의 표를 비교한다.
#
# 끝나면(Ctrl-C 포함) 메모리 상한을 원래 값으로 되돌리고 API · DB 가 Ready 인지 확인한다.
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

PHASES="${PHASES:-a b c}"                             # 실행할 단계 (예: PHASES="a" 또는 "c")
MEM_LIMIT="${MEM_LIMIT:-128Mi}"                       # c 에서 낮출 메모리 상한
LOAD_SECONDS="${LOAD_SECONDS:-120}"                   # c 의 부하 시간
LOAD_CONCURRENCY="${LOAD_CONCURRENCY:-20}"            # c 의 동시 요청 수
PHASE_ALERT_TIMEOUT="${PHASE_ALERT_TIMEOUT:-180}"     # 단계마다 알림을 기다리는 최대 초
PHASE_GAP_SECONDS="${PHASE_GAP_SECONDS:-60}"          # 단계 사이 정상 트래픽 (앞 단계 알림이 풀리도록)
PROBE_INTERVAL="${PROBE_INTERVAL:-0.5}"

ORIG_MEM_LIMIT=""
ORIG_MEM_REQUEST=""
MEM_CHANGED=0
PROBE_PID=""
PROBE_FILE=""
SUMMARY=""

# ── 측정 ────────────────────────────────────────────────────────────

# 실험 링크를 PROBE_INTERVAL 마다 요청해 "epoch초 상태코드 응답초" 를 기록한다. 302 가 아니면 실패로 본다.
probe_start() {
  PROBE_FILE="${EVENTS%.events.tsv}.probe.tsv"
  : >"$PROBE_FILE"
  (
    while :; do
      r=$(curl -s -o /dev/null --max-time 2 -w '%{http_code} %{time_total}' "$API_URL/$SCN_CODE" || true)
      printf '%s %s\n' "$(date +%s.%N)" "${r:-000 2}" >>"$PROBE_FILE"
      sleep "$PROBE_INTERVAL"
    done
  ) &
  PROBE_PID=$!
}

probe_stop() {
  [ -n "$PROBE_PID" ] || return 0
  kill "$PROBE_PID" 2>/dev/null
  wait "$PROBE_PID" 2>/dev/null || true
  PROBE_PID=""
}

# probe 기록에서 [from, to] 구간의 실패 수 · 전체 수 · 첫 실패부터 마지막 실패까지 시간을 계산한다.
probe_stats() {
  python3 - "$PROBE_FILE" "$1" "$2" <<'PY'
import sys
path, start, end = sys.argv[1], float(sys.argv[2]), float(sys.argv[3])
rows = []
for line in open(path):
    p = line.split()
    if len(p) >= 2 and start <= float(p[0]) <= end:
        rows.append((float(p[0]), p[1]))
fails = [t for t, code in rows if code != "302"]
gap = (fails[-1] - fails[0]) if len(fails) > 1 else 0.0
pct = 100 * len(fails) / len(rows) if rows else 0.0
print(f"{len(fails)} {len(rows)} {pct:.1f} {gap:.1f}")
PY
}

# 단계 결과 한 줄을 사건과 요약 표에 남긴다.
record() {
  local phase=$1 from=$2 to=$3 extra=${4:-} fails total pct gap
  read -r fails total pct gap < <(probe_stats "$from" "$to")
  event MEASURE "$phase: 응답 끊김 ${gap}초, 실패 ${fails}/${total} (${pct}%) ${extra}"
  SUMMARY+="| ${phase} | ${gap}초 | ${fails}/${total} (${pct}%) | $(awk -v a="$from" -v b="$to" 'BEGIN{printf "%.0f", b-a}')초 | ${extra} |"$'\n'
}

api_restarts() {
  kc get pod -l app.kubernetes.io/name=snip-api \
    -o jsonpath='{range .items[*]}{.status.containerStatuses[?(@.name=="snip-api")].restartCount}{" "}{end}' 2>/dev/null |
    awk '{s=0; for (i=1;i<=NF;i++) s+=$i; print s}'
}

api_last_reason() {
  kc get pod -l app.kubernetes.io/name=snip-api \
    -o jsonpath='{range .items[*]}{.status.containerStatuses[?(@.name=="snip-api")].lastState.terminated.reason}{" "}{end}' 2>/dev/null
}

# API 컨테이너가 쓰는 메모리(MiB). cgroup v2 → v1 순서로 읽는다. 컨테이너가 죽어 있으면 빈 값.
api_mem_mib() {
  local pod
  pod=$(kc get pod -l app.kubernetes.io/name=snip-api -o name 2>/dev/null | head -1)
  [ -n "$pod" ] || return 0
  kc exec "$pod" -c snip-api -- sh -c \
    'cat /sys/fs/cgroup/memory.current 2>/dev/null || cat /sys/fs/cgroup/memory/memory.usage_in_bytes' 2>/dev/null |
    awk '{printf "%d", $1/1048576}' || true   # 재시작 중이라 못 읽으면 빈 값 (set -e 로 끝나지 않게)
}

# k8s 메모리 수량(128Mi, 1Gi 등)을 바이트로. 비어 있으면 빈 값.
mem_bytes() {
  [ -n "$1" ] || return 0
  python3 - "$1" <<'PY2'
import re, sys
n, u = re.fullmatch(r"([0-9.]+)([A-Za-z]*)", sys.argv[1]).groups()
mul = {"": 1, "k": 10**3, "M": 10**6, "G": 10**9, "Ki": 2**10, "Mi": 2**20, "Gi": 2**30}[u]
print(int(float(n) * mul))
PY2
}

# ── 단계 ────────────────────────────────────────────────────────────

phase_a() {
  local pod from to
  pod=$(kc get pod -l app.kubernetes.io/name=snip-api -o name | head -1)
  from=$(date +%s.%N)
  kc delete "$pod" --grace-period=0 --force >/dev/null 2>&1
  event FAULT "a: $pod 강제 삭제 (replicas=$(kc get deploy snip-api -o jsonpath='{.spec.replicas}'))"
  local fault_at
  fault_at=$(now_iso)
  kc rollout status deploy/snip-api --timeout=300s >/dev/null || true
  event API_READY "a: Deployment Ready"
  wait_recovered 300
  to=$(date +%s.%N)
  record a "$from" "$to" "재시작 $(api_restarts)회"
  ALERT_TIMEOUT=$PHASE_ALERT_TIMEOUT wait_alert SnipChaosApiDown && wait_report "$fault_at" || true
}

phase_b() {
  local from to fault_at before
  before=$(api_restarts)
  from=$(date +%s.%N)
  kc delete pod snip-db-0 --grace-period=0 --force >/dev/null 2>&1
  event FAULT "b: snip-db-0 강제 삭제"
  fault_at=$(now_iso)
  kc rollout status statefulset/snip-db --timeout=300s >/dev/null || true
  event DB_READY "b: snip-db Ready"
  wait_recovered 300
  to=$(date +%s.%N)
  record b "$from" "$to" "API 재시작 ${before} → $(api_restarts)회 (늘지 않아야 API 가 연결을 다시 잡은 것)"
  ALERT_TIMEOUT=$PHASE_ALERT_TIMEOUT wait_alert SnipChaosHigh5xxRate && wait_report "$fault_at" || true
}

# 부하: 목록 · 통계 API 를 LOAD_CONCURRENCY 개 스레드로 LOAD_SECONDS 동안 요청한다.
load_run() {
  python3 - "$API_URL" "$SCN_USER_ID" "$SCN_LINK_ID" "$LOAD_CONCURRENCY" "$LOAD_SECONDS" <<'PY'
import sys, threading, time, urllib.request
api, uid, lid, n, secs = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4]), float(sys.argv[5])
paths = [f"/api/links?page=1&pageSize=100", f"/api/links/{lid}/analytics?visitTimeGranularity=hour"]
end = time.monotonic() + secs
def worker(i):
    while time.monotonic() < end:
        req = urllib.request.Request(api + paths[i % 2], headers={"X-User-Id": uid})
        try:
            urllib.request.urlopen(req, timeout=5).read()
        except Exception:
            time.sleep(0.2)
threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(n)]
for t in threads: t.start()
for t in threads: t.join()
PY
}

phase_c() {
  local from to fault_at base peak=0 m restarts0 load_pid
  ORIG_MEM_LIMIT=$(kc get deploy snip-api -o jsonpath='{.spec.template.spec.containers[?(@.name=="snip-api")].resources.limits.memory}')
  ORIG_MEM_REQUEST=$(kc get deploy snip-api -o jsonpath='{.spec.template.spec.containers[?(@.name=="snip-api")].resources.requests.memory}')
  base=$(api_mem_mib)
  event MEASURE "c: 평소 메모리 ${base:-?}MiB, 원래 상한 ${ORIG_MEM_LIMIT:-없음} · 요청 ${ORIG_MEM_REQUEST:-없음}"
  restarts0=$(api_restarts)
  from=$(date +%s.%N)
  # 요청(requests)이 새 상한보다 크면 k8s 가 거부하므로 요청도 상한까지 낮춘다 (끝나면 둘 다 되돌림)
  if [ -n "$ORIG_MEM_REQUEST" ] && [ "$(mem_bytes "$ORIG_MEM_REQUEST")" -gt "$(mem_bytes "$MEM_LIMIT")" ]; then
    kc set resources deploy/snip-api -c snip-api --limits=memory="$MEM_LIMIT" --requests=memory="$MEM_LIMIT" >/dev/null
  else
    kc set resources deploy/snip-api -c snip-api --limits=memory="$MEM_LIMIT" >/dev/null
  fi
  MEM_CHANGED=1
  event FAULT "c: snip-api 메모리 상한 ${ORIG_MEM_LIMIT} → ${MEM_LIMIT}, 부하 ${LOAD_CONCURRENCY}개 ${LOAD_SECONDS}초"
  fault_at=$(now_iso)
  kc rollout status deploy/snip-api --timeout=120s >/dev/null 2>&1 || event ROLLOUT_STUCK "c: 새 상한으로 Ready 가 되지 않음 (시작하자마자 메모리 초과일 수 있음)"
  load_run &
  load_pid=$!
  while kill -0 "$load_pid" 2>/dev/null; do
    m=$(api_mem_mib)
    [ -n "$m" ] && [ "$m" -gt "$peak" ] && peak=$m
    sleep 2
  done
  wait "$load_pid" 2>/dev/null || true
  event LOAD_DONE "c: 부하 끝, 최대 메모리 ${peak}MiB, 재시작 ${restarts0} → $(api_restarts)회, 마지막 종료 이유 [$(api_last_reason)]"
  ALERT_TIMEOUT=$PHASE_ALERT_TIMEOUT wait_alert SnipChaosOOMKilled && wait_report "$fault_at" || true
  ALERT_TIMEOUT=30 wait_alert SnipChaosPodRestarting || true
  local crash rs_end reason
  rs_end=$(api_restarts)
  reason=$(api_last_reason)
  crash=$(kc get pod -l app.kubernetes.io/name=snip-api \
    -o jsonpath='{range .items[*]}{.status.containerStatuses[?(@.name=="snip-api")].state.waiting.reason}{" "}{end}' 2>/dev/null)
  restore_mem
  wait_recovered 300
  to=$(date +%s.%N)
  record c "$from" "$to" "평소 ${base:-?}MiB · 최대 ${peak}MiB, 재시작 ${restarts0} → ${rs_end}회, 마지막 종료 이유 [${reason}], 대기 상태 [${crash}]"
}

restore_mem() {
  [ "$MEM_CHANGED" = 1 ] || return 0
  # 상한과 요청을 한 번에 되돌린다 (요청만 먼저 올리면 요청 > 상한 으로 거부된다)
  local req_arg=()
  [ -n "$ORIG_MEM_REQUEST" ] && req_arg=(--requests=memory="$ORIG_MEM_REQUEST")
  if [ -n "$ORIG_MEM_LIMIT" ]; then
    kc set resources deploy/snip-api -c snip-api --limits=memory="$ORIG_MEM_LIMIT" "${req_arg[@]}" >/dev/null
  else
    # 원래 상한이 없었다면 상한을 먼저 지우고 요청을 되돌린다
    kc patch deploy snip-api --type=json \
      -p '[{"op":"remove","path":"/spec/template/spec/containers/0/resources/limits/memory"}]' >/dev/null
    [ ${#req_arg[@]} -eq 0 ] || kc set resources deploy/snip-api -c snip-api "${req_arg[@]}" >/dev/null
  fi
  MEM_CHANGED=0
  kc rollout status deploy/snip-api --timeout=300s >/dev/null || log "경고: 상한을 되돌린 뒤 snip-api 가 Ready 가 아닙니다"
  event MEM_RESTORED "c: 메모리 상한 ${ORIG_MEM_LIMIT:-없음} · 요청 ${ORIG_MEM_REQUEST:-없음} 으로 되돌림"
}

# ── 정리 ────────────────────────────────────────────────────────────

restore() {
  local rc=$? out
  set +e
  restore_mem
  kc rollout status statefulset/snip-db --timeout=300s >/dev/null || log "경고: snip-db 가 Ready 가 아닙니다"
  kc rollout status deploy/snip-api --timeout=300s >/dev/null || log "경고: snip-api 가 Ready 가 아닙니다"
  probe_stop
  traffic_stop
  cleanup_data
  if [ -n "$EVENTS" ]; then
    finish
    out="${EVENTS%.events.tsv}.md"
    {
      printf '\n## c2 측정 (probe: %s초마다 실험 링크 요청, 302 가 아니면 실패)\n\n' "$PROBE_INTERVAL"
      printf '| 단계 | 응답 끊김 (첫 실패 ~ 마지막 실패) | 실패 / 전체 | 단계 길이 | 비고 |\n|---|---|---|---|---|\n'
      printf '%s' "$SUMMARY"
      printf '\nreplicas=%s, 메모리 상한 %s, MEM_LIMIT=%s\n' \
        "$(kc get deploy snip-api -o jsonpath='{.spec.replicas}')" "${ORIG_MEM_LIMIT:-?}" "$MEM_LIMIT"
    } >>"$out"
  fi
  exit "$rc"
}

main() {
  command -v curl >/dev/null || die "curl 이 없습니다"
  preflight
  case " $PHASES " in *" c "*)
    grep -q '"value":\[[0-9.]*,"1"\]' <<<"$(prom_query 'up{job="kube-state-metrics"}')" ||
      log "경고: Prometheus 가 kube-state-metrics 를 수집하지 않습니다 (#85). c 의 OOMKilled · PodRestarting 알림은 울리지 않습니다" ;;
  esac
  confirm "실험 c2 ($PHASES): snip-chaos 의 API · DB Pod 를 강제로 지우고 메모리 상한을 ${MEM_LIMIT} 로 낮춥니다 (최대 약 20분)."

  begin c2-self-heal
  trap restore EXIT
  trap 'exit 130' INT TERM

  link_create
  traffic_start
  probe_start
  log "정상 트래픽 ${BASELINE_SECONDS}초"
  sleep "$BASELINE_SECONDS"

  local p first=1
  for p in $PHASES; do
    if [ "$first" = 0 ]; then
      log "다음 단계 전 정상 트래픽 ${PHASE_GAP_SECONDS}초"
      sleep "$PHASE_GAP_SECONDS"
    fi
    first=0
    case "$p" in
      a) phase_a ;;
      b) phase_b ;;
      c) phase_c ;;
      *) die "PHASES 는 a b c 중에서 고릅니다 (PHASES=$PHASES)" ;;
    esac
  done
}

main "$@"
