#!/usr/bin/env bash
# 부하 테스트 단계 전환 (docs/infra.md 5장). 개발 환경(snip-dev)에서만 쓴다.
#
#   ./stage.sh status          지금 어느 단계인지 (API 수, Redis · 클릭 저장 방식, 통계 DB)
#   ./stage.sh lb              ② 로드 밸런서 + API 4     캐시 끔, 클릭은 DB 에 바로
#   ./stage.sh cache           ③ + 읽기 캐시             캐시 켬, 클릭은 DB 에 바로
#   ./stage.sh full            ④ + Write-behind          매니페스트 그대로 (캐시 켬, 클릭은 큐로)
#                              ⑤ DB 복제는 migrate-db.sh dev 로 옮긴 뒤 full 로 잰다
#   ./stage.sh seed [링크 수 클릭 수 쏠림] < loadtest/seed.sql
#                              측정 데이터를 다시 채우고 링크 캐시를 비운다 (기본 10000 500000 3)
#   ./stage.sh workers N       추가 실험: API Pod 마다 uvicorn worker N개 (1 이면 원래대로).
#                              단계(lb · cache · full)와 따로 유지된다. Pod 당 DB 연결은 약 15 로 맞춘다
#
# ① 기준선(API 1, DB 1)은 이 스크립트로 만들 수 없다. scale-out.sh dev 를 돌리기 전에 잰다.
#
# 기능은 API 의 환경변수로 끈다 (kubectl set env → API 가 다시 뜬다).
#   REDIS_SENTINELS  비우면 캐시 · 클릭 큐 모두 끔
#   CLICK_WRITE_MODE direct: 클릭을 DB 에 바로 / stream: 큐로 (Write-behind)
# 측정이 끝나면 full 로 돌려 둔다. scale-out.sh dev 를 다시 적용해도 full 로 돌아간다.
set -euo pipefail
SELF=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")

NS=snip-dev
DEPLOY_DIR=$HOME/snip-backend-dev
SENTINELS=snip-redis-sentinel:26379
log() { printf '\n\033[1;34m[stage %s]\033[0m %s\n' "$NS" "$*"; }
die() { printf '\033[1;31m[stage %s]\033[0m %s\n' "$NS" "$*" >&2; exit 1; }
k() { kubectl -n "$NS" "$@"; }

api_env() {  # 이름 → 값 (없으면 빈 문자열)
  k get deploy/snip-api -o jsonpath="{.spec.template.spec.containers[?(@.name==\"snip-api\")].env[?(@.name==\"$1\")].value}"
}

# 통계 DB: DB 복제로 옮긴 뒤에만 replica 를 쓴다. 옮기기 전에 snip-pg-ro 를 가리키면
# 접속 실패 → primary 로 되돌아가는 과정이 측정에 섞이므로 아예 뺀다.
read_host_arg() {
  if k get svc snip-pg-ro >/dev/null 2>&1; then echo DATABASE_READ_HOST=snip-pg-ro; else echo DATABASE_READ_HOST-; fi
}

redis_master() {  # Sentinel 이 알려 주는 현재 master Pod 이름 (Redis 가 없으면 빈 문자열)
  k exec snip-redis-0 -c sentinel -- redis-cli -p 26379 sentinel get-master-addr-by-name snip 2>/dev/null \
    | head -1 | cut -d. -f1 | tr -d '\r' || true
}

status() {
  local sentinels mode read ready workers pool over
  sentinels=$(api_env REDIS_SENTINELS); mode=$(api_env CLICK_WRITE_MODE); read=$(api_env DATABASE_READ_HOST)
  workers=$(api_env WEB_CONCURRENCY); pool=$(api_env DB_POOL_SIZE); over=$(api_env DB_MAX_OVERFLOW)
  workers=${workers:-1}; pool=${pool:-5}; over=${over:-10}
  ready=$(k get deploy/snip-api -o jsonpath='{.status.readyReplicas}/{.spec.replicas}')
  local stage=?
  if [[ -z $sentinels ]]; then stage="② lb"
  elif [[ $mode == stream ]]; then stage="④ full"
  else stage="③ cache"; fi
  if [[ $(k get svc db -o jsonpath='{.spec.selector.cnpg\.io/cluster}' 2>/dev/null) == snip-pg ]]; then
    [[ $stage == "④ full" ]] && stage="⑤ full + DB 복제"
    db="CloudNativePG (primary 1 + replica 2)"
  else
    db="단일 PostgreSQL (snip-db-0)"
  fi
  cat <<EOF
단계          $stage
API           $ready (준비/목표)
캐시 · 큐     ${sentinels:-꺼짐}
클릭 저장     ${mode:-direct}
DB            $db
통계 읽기     ${read:-primary}
uvicorn       Pod 당 worker ${workers}개 × DB 연결 $((pool + over)) = $((workers * (pool + over)))
EOF
  local master; master=$(redis_master)
  [[ -n $master ]] && echo "클릭 큐 길이  $(k exec "$master" -c redis -- redis-cli xlen snip:clicks | tr -d '\r')"
  return 0
}

switch() {
  exec 9>"$DEPLOY_DIR/.deploy.lock"
  echo "배포 잠금 대기 중 ($DEPLOY_DIR/.deploy.lock)..."
  flock -w 900 9 || die "다른 배포·롤백이 끝나지 않았습니다."
  log "API 환경변수 변경: $*"
  k set env deploy/snip-api "$@" "$(read_host_arg)"
  k rollout status deploy/snip-api --timeout=420s
  status
}

seed() {
  local links=${1:-10000} clicks=${2:-500000} skew=${3:-3}
  [[ -t 0 ]] && die "seed.sql 을 표준 입력으로 주세요: ./stage.sh seed < loadtest/seed.sql"
  log "데이터 채우기 (링크 $links, 클릭 $clicks, 쏠림 $skew)"
  if [[ $(k get svc db -o jsonpath='{.spec.selector.cnpg\.io/cluster}' 2>/dev/null) == snip-pg ]]; then
    local primary
    primary=$(k get pod -l cnpg.io/cluster=snip-pg,cnpg.io/instanceRole=primary -o jsonpath='{.items[0].metadata.name}')
    [[ -n $primary ]] || die "DB primary 를 찾지 못했습니다."
    k exec -i "$primary" -c postgres -- psql -d snip -v links="$links" -v clicks="$clicks" -v skew="$skew"
  else
    k exec -i snip-db-0 -c snip-db -- sh -c \
      "psql -U \"\$POSTGRES_USER\" -d \"\$POSTGRES_DB\" -v links=$links -v clicks=$clicks -v skew=$skew"
  fi
  # seed.sql 은 테스트 링크를 지우고 새 id 로 다시 만든다. 캐시에 옛 id 가 남으면
  # 최대 5분간 클릭이 없는 링크를 가리켜 버려진다. 그래서 링크 캐시를 비운다.
  local master; master=$(redis_master)
  if [[ -n $master ]]; then
    log "링크 캐시 비우기 ($master)"
    k exec "$master" -c redis -- sh -c "redis-cli --scan --pattern 'snip:link:*' | xargs -r redis-cli del" >/dev/null
  fi
  log "완료. 캐시가 빈 상태입니다 (채워진 상태를 재려면 smoke 로 먼저 데워 주세요)."
}

# 추가 실험 (loadtest/README.md 8장): API 의 CPU 한계(uvicorn 프로세스 1개)를 없애 다음 병목을 본다.
# worker 마다 DB 연결 풀이 따로 생기므로 Pod 당 연결 수(= 동시 처리 요청 수)를 약 15 로 맞춘다.
# 그래야 바뀌는 것이 CPU 를 쓰는 프로세스 수뿐이고, DB 의 max_connections 도 넘지 않는다.
workers() {
  local n=${1:-}
  [[ $n =~ ^[1-9]$ ]] || die "사용법: ./stage.sh workers <1~9>"
  if (( n == 1 )); then
    switch WEB_CONCURRENCY- DB_POOL_SIZE- DB_MAX_OVERFLOW-
    return
  fi
  local pool=$(( 5 / n )) over
  (( pool >= 1 )) || pool=1
  over=$(( 15 / n - pool ))
  (( over >= 1 )) || over=1
  switch WEB_CONCURRENCY="$n" DB_POOL_SIZE="$pool" DB_MAX_OVERFLOW="$over"
}

case ${1:-} in
  status) status ;;
  lb)     switch REDIS_SENTINELS- CLICK_WRITE_MODE=direct ;;
  cache)  switch REDIS_SENTINELS=$SENTINELS CLICK_WRITE_MODE=direct ;;
  full)   switch REDIS_SENTINELS=$SENTINELS CLICK_WRITE_MODE=stream ;;
  seed)   shift; seed "$@" ;;
  workers) shift; workers "$@" ;;
  *) sed -n '2,19p' "$SELF" | sed 's/^# \{0,1\}//'; exit 2 ;;
esac
