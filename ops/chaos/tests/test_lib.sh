#!/usr/bin/env bash
# shellcheck disable=SC2016,SC2034
# lib.sh 의 잠금 · 실행 ID · 정리 범위 시험 (#134). 서버 · 쿠버네티스 없이 가짜 kubectl 로 돈다.
#   bash ops/chaos/tests/test_lib.sh      (Linux · WSL: flock 필요)
# 정적 검사 (ops 폴더에서):
#   docker run --rm -v "$PWD:/ops:ro" -w /ops koalaman/shellcheck:stable -x -P SCRIPTDIR chaos/*.sh chaos/tests/*.sh
# check 는 검사식을 작은따옴표 문자열로 받아 나중에 eval 한다 → 그 안의 $ · 변수 사용을 shellcheck 가 못 본다.
#   그래서 2행에서 SC2016 · SC2034 를 끔. 파일 전체에 걸리려면 shebang 바로 다음 줄이어야 함.
set -uo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
LIB="$HERE/../lib.sh"
WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
FAILS=0

ok() { printf 'ok   %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; FAILS=$((FAILS + 1)); }
check() { if eval "$2"; then ok "$1"; else fail "$1"; fi; }

# 가짜 kubectl: exec 로 들어온 SQL 을 저장하고, 조회에는 고정값을 준다
mkdir -p "$WORK/bin"
cat >"$WORK/bin/kubectl" <<'EOF'
#!/usr/bin/env bash
case "$*" in
  *" exec "*) cat >>"$FAKE_SQL" ;;
  *"get ns snip-chaos"*) printf 'chaos' ;;
  *"limits.memory"*) printf '512Mi' ;;
  *"spec.replicas"*) printf '1' ;;
  *"get deploy snip-api"*) printf 'hjkim18/snip-backend:dev-83' ;;
  *) echo "kubectl $*" >>"$FAKE_KUBECTL_LOG" ;;
esac
EOF
# 가짜 docker: 남은 k6 컨테이너 목록은 FAKE_K6, 지운 이름은 FAKE_DOCKER_LOG 에
cat >"$WORK/bin/docker" <<'EOF'
#!/usr/bin/env bash
case "$1" in
  ps) for n in $FAKE_K6; do echo "$n"; done ;;
  rm) echo "rm ${*: -1}" >>"$FAKE_DOCKER_LOG" ;;
esac
EOF
chmod +x "$WORK/bin/kubectl" "$WORK/bin/docker"
export PATH="$WORK/bin:$PATH" FAKE_SQL="$WORK/sql.txt" FAKE_K6="" \
  FAKE_DOCKER_LOG="$WORK/docker.log" FAKE_KUBECTL_LOG="$WORK/kubectl.log"
export CHAOS_LOCK="$WORK/chaos.lock" RESULTS_DIR="$WORK/results" HOME="$WORK"

# 한 스크립트처럼 lib.sh 를 불러 명령을 실행한다 (die 는 exit 1)
run_lib() { bash -c "source '$LIB'; $1" 2>&1; }

# ── 잠금 ────────────────────────────────────────────────────────────────
bash -c "source '$LIB'; chaos_lock 'c2-self-heal.sh MODE=before'; touch '$WORK/held'; sleep 3" 2>/dev/null &
holder=$!
for _ in $(seq 50); do [ -f "$WORK/held" ] && break; sleep 0.1; done

out=$(run_lib "chaos_lock 'c5-code-scan.sh MODE=after'; echo GOT")
check "잠금 중 두 번째 실행은 멈춘다" '[[ "$out" != *GOT* ]]'
check "멈출 때 잡은 쪽을 보여 준다" '[[ "$out" == *"c2-self-heal.sh MODE=before"* && "$out" == *"pid $holder"* ]]'

wait "$holder"
out=$(run_lib "chaos_lock 'cleanup.sh'; echo GOT")
check "앞 실행이 끝나면 잠금을 잡는다" '[[ "$out" == *GOT* ]]'
check "잠금 파일에 새로 잡은 쪽이 적힌다" 'grep -q "^cleanup.sh (pid" "$CHAOS_LOCK"'

# 잡은 프로세스가 비정상 종료(kill -9)해도 잠금은 풀린다
bash -c "source '$LIB'; chaos_lock 'c1-list-db.sh MODE=before'; exec sleep 30" 2>/dev/null &
victim=$!
sleep 0.5
kill -9 "$victim"; wait "$victim" 2>/dev/null
out=$(run_lib "chaos_lock 'c1-list-db.sh MODE=after'; echo GOT")
check "kill -9 뒤에도 잠금이 풀린다" '[[ "$out" == *GOT* ]]'

# ── 실행 ID ─────────────────────────────────────────────────────────────
out=$(run_lib "MODE=before; begin c3-user-spoof; echo \"RUN=\$RUN_ID USER=\$CHAOS_RUN_USER EV=\$EVENTS\"")
run_id=$(sed -n 's/.*RUN=\([^ ]*\).*/\1/p' <<<"$out")
check "실행 ID 형식 c3b + 일시분초 8자리" '[[ "$run_id" =~ ^c3b[0-9]{8}$ ]]'
check "실험 사용자 접두어 ops-chaos-<실행 ID>" '[[ "$out" == *"USER=ops-chaos-$run_id "* ]]'
check "c3 공격자 이름까지 30자 이내" '[ "$(( ${#run_id} + 10 + 9 ))" -le 30 ]'
check "결과 파일 이름 형식은 그대로" '[[ "$out" =~ EV=.*/c3-user-spoof-before-[0-9]{8}T[0-9]{6}Z\.events\.tsv ]]'
check "START 사건에 실행 ID" 'grep -q "run=$run_id" "$RESULTS_DIR"/c3-user-spoof-before-*.events.tsv'

out=$(run_lib "MODE=after; CHAOS_USER=ops-chaos-longname; begin c5-code-scan; echo GOT")
check "CHAOS_USER 가 길면 시작하지 않는다" '[[ "$out" != *GOT* && "$out" == *"너무 깁니다"* ]]'

out=$(run_lib "link_create; echo GOT")
check "begin 전 link_create 는 멈춘다" '[[ "$out" != *GOT* ]]'

# ── 정리 범위 ───────────────────────────────────────────────────────────
: >"$FAKE_SQL"
run_lib "CHAOS_RUN_USER=ops-chaos-c3b07141043; cleanup_data" >/dev/null
check "기본은 이번 실행분만 지운다" 'grep -q "LIKE '"'"'ops-chaos-c3b07141043%'"'"'" "$FAKE_SQL" && ! grep -q "LIKE '"'"'ops-chaos%'"'"'" "$FAKE_SQL"'
check "#128 의 clicks 잠금 · 트랜잭션은 그대로" 'grep -q "LOCK TABLE clicks" "$FAKE_SQL" && grep -q "^COMMIT;" "$FAKE_SQL"'

: >"$FAKE_SQL"
run_lib "CHAOS_RUN_USER=ops-chaos-c3b07141043; cleanup_data all" >/dev/null
check "all 은 모든 실행분(ops-chaos*)" '[ "$(grep -c "LIKE '"'"'ops-chaos%'"'"'" "$FAKE_SQL")" -eq 3 ]'

: >"$FAKE_SQL"
out=$(run_lib "cleanup_data")
check "실행 ID 가 없으면 아무것도 지우지 않는다" '[ ! -s "$FAKE_SQL" ] && [[ "$out" == *"지울 데이터가 없습니다"* ]]'

# ── 실험 스크립트 · cleanup.sh · set-image.sh · timeline.sh ─────────────
CHAOS="$HERE/.."
check "c3 공격 사용자는 이번 실행 접두어" 'grep -q -- "--prefix \"\$CHAOS_RUN_USER\"" "$CHAOS/c3-user-spoof.sh"'
check "c5 시드 사용자는 이번 실행 접두어" 'grep -q "\${CHAOS_RUN_USER}-c5" "$CHAOS/c5-code-scan.sh"'
check "c1 · c5 k6 이름은 실행 ID 포함" '[ "$(grep -c "K6_NAME=\"\$K6_PREFIX-\$RUN_ID\"" "$CHAOS/c1-list-db.sh" "$CHAOS/c5-code-scan.sh" | grep -c ":1$")" -eq 2 ]'

# cleanup.sh: 실험 중이면 아무것도 하지 않는다
: >"$FAKE_SQL"; : >"$FAKE_DOCKER_LOG"
bash -c "source '$LIB'; chaos_lock 'c5-code-scan.sh MODE=before'; touch '$WORK/held2'; sleep 3" 2>/dev/null &
holder=$!
for _ in $(seq 50); do [ -f "$WORK/held2" ] && break; sleep 0.1; done
out=$(FAKE_K6="snip-chaos-k6-c5b07141043" bash "$CHAOS/cleanup.sh" 2>&1)
check "실험 중 cleanup.sh 는 멈춘다" '[[ "$out" == *"다른 실험이 실행 중"* ]] && [ ! -s "$FAKE_SQL" ] && [ ! -s "$FAKE_DOCKER_LOG" ]'
out=$(bash "$CHAOS/set-image.sh" dev-84 2>&1)
check "실험 중 set-image.sh 는 멈춘다" '[[ "$out" == *"다른 실험이 실행 중"* ]] && ! grep -q "set image" "$FAKE_KUBECTL_LOG" 2>/dev/null'
wait "$holder"

# cleanup.sh: 잠금이 풀리면 모든 실행분 · 남은 k6 를 지운다
out=$(FAKE_K6="snip-chaos-k6-c1b07120000 snip-chaos-k6-c5a07130000" bash "$CHAOS/cleanup.sh" 2>&1)
check "cleanup.sh 는 ops-chaos* 전부를 지운다" '[ "$(grep -c "LIKE '"'"'ops-chaos%'"'"'" "$FAKE_SQL")" -eq 3 ]'
check "cleanup.sh 는 남은 k6 를 모두 지운다" 'grep -q "rm snip-chaos-k6-c1b07120000" "$FAKE_DOCKER_LOG" && grep -q "rm snip-chaos-k6-c5a07130000" "$FAKE_DOCKER_LOG"'

# timeline.sh: 결과를 다시 만들어도 실행 ID 가 남는다
ev="$RESULTS_DIR/c2-self-heal-after-20261207T141043Z.events.tsv"
printf '2026-12-07T14:10:43Z\tSTART\tMODE=after run=c2a07141043 image=x\n' >"$ev"
bash "$CHAOS/timeline.sh" "$ev" >/dev/null 2>&1
check "timeline.sh 결과에 실행 ID" 'grep -q "실행 ID: c2a07141043 (실험 사용자 ops-chaos-c2a07141043\*)" "${ev%.events.tsv}.md"'

echo
if [ "$FAILS" -eq 0 ]; then echo "모두 통과"; else echo "실패 $FAILS 건"; exit 1; fi
