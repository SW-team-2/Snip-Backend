#!/usr/bin/env bash
# 배포 이력 기록 · 조회 · 롤백.
#
# 팀 서버의 배포 폴더(~/snip-backend, 개발은 ~/snip-backend-dev)에 놓고 쓴다.
# Jenkins 가 배포할 때마다 이 파일을 배포 폴더로 복사하므로 레포 버전과 항상 같다.
#
#   ./deployctl.sh history [N]                         최근 N건(기본 10) 이력
#   ./deployctl.sh rollback <image_tag> [--dry-run] [--by 이름] [--reason 사유]
#   ./deployctl.sh record-deploy <image> <commit> <build_number>   (Jenkins 전용)
#
# 이력 파일: <배포 폴더>/deploy-history.jsonl — 한 줄에 JSON 하나
#   {"ts","type":"deploy","image","image_tag","commit","build_number","alembic_head"}
#   {"ts","type":"rollback","image","image_tag","from_image_tag","alembic_head","result","by","reason"}
#
# 실행 방식은 .env 의 DEPLOY_RUNTIME 으로 정한다 (Jenkins 가 기록).
#   compose(기본) : docker compose 로 fastapi-app / db 서비스를 다룬다.
#   k8s           : K8S_NAMESPACE 의 deploy/snip-api, snip-db-0 을 kubectl 로 다룬다 (ops/k8s).
#
# 종료 코드: 0 성공 · 1 실행 실패(롤백 실패 시 원래 이미지로 복귀) · 2 잘못된 사용/이력에 없음 · 3 마이그레이션 보호로 거부
#
# 주의: 다음 Jenkins 배포는 .env 를 새로 만들어 롤백한 이미지를 덮어쓴다.
#       원인 코드를 고치거나 되돌린 커밋이 배포될 때까지 deploy 브랜치에 push 하지 않는다.

set -euo pipefail

# 배포 폴더 = 이 스크립트가 있는 폴더 (절대 경로).
# 환경변수 DEPLOY_DIR 은 쓰지 않는다. Jenkins 는 상대 경로(snip-backend)를 넘기고 그 폴더로 cd 한 뒤
# 이 스크립트를 부르므로, 물려받은 값을 쓰면 snip-backend/snip-backend 를 찾다가 실패한다.
DEPLOY_DIR="$(cd "$(dirname "$0")" && pwd)"
HISTORY="$DEPLOY_DIR/deploy-history.jsonl"
ENV_FILE="$DEPLOY_DIR/.env"
LOCK_FILE="$DEPLOY_DIR/.deploy.lock"
HEALTH_RETRIES="${HEALTH_RETRIES:-15}"   # 2초 간격 (Jenkins 배포와 같은 30초)
# k8s 롤아웃 대기. API Pod 4개를 하나씩 교체하므로(새 Pod Ready → 기존 Pod 종료) 넉넉히 둔다.
K8S_ROLLOUT_TIMEOUT="${K8S_ROLLOUT_TIMEOUT:-420s}"
LOCK_WAIT="${LOCK_WAIT:-300}"           # 다른 배포·롤백을 기다리는 최대 초

log() { printf '[deployctl] %s\n' "$*" >&2; }
die() { local code=$1; shift; log "$*"; exit "$code"; }

now() { date -u +%Y-%m-%dT%H:%M:%SZ; }

# JSON 문자열 값으로 쓸 수 있게 \ 와 " 를 이스케이프하고 제어 문자는 공백으로 바꾼다.
json_str() {
  local s=${1//\\/\\\\}
  s=${s//\"/\\\"}
  printf '"%s"' "$(printf '%s' "$s" | tr '\000-\037' ' ')"
}

# 이 스크립트가 쓴 한 줄에서 문자열 필드 하나를 꺼낸다. (따옴표가 없는 필드에만 쓴다)
field() { sed -n "s/.*\"$1\":\"\([^\"]*\)\".*/\1/p"; }

image_tag_of() { local name=${1##*/}; [[ $name == *:* ]] && printf '%s' "${name#*:}" || printf 'unknown'; }

env_value() { grep "^$1=" "$ENV_FILE" | tail -n1 | cut -d= -f2-; }
RUNTIME=$(env_value DEPLOY_RUNTIME 2>/dev/null || true); RUNTIME=${RUNTIME:-compose}
NS=$(env_value K8S_NAMESPACE 2>/dev/null || true)
[[ $RUNTIME != k8s || -n $NS ]] || die 2 "DEPLOY_RUNTIME=k8s 인데 .env 에 K8S_NAMESPACE 가 없습니다."
kube() { kubectl -n "$NS" "$@"; }

current_image() {
  if [[ $RUNTIME == k8s ]]; then
    kube get deploy/snip-api -o jsonpath='{.spec.template.spec.containers[?(@.name=="snip-api")].image}'
  else
    env_value APP_IMAGE
  fi
}

# DB 에 적용된 alembic 리비전. 여러 개(브랜치)면 쉼표로 잇는다.
db_revision() {
  if [[ $RUNTIME == k8s ]]; then
    # DB 복제(CloudNativePG)로 옮겼으면 Service db 가 snip-pg 의 primary 를 가리킨다 (ops/k8s/app/migrate-db.sh).
    if [[ $(kube get svc db -o jsonpath='{.spec.selector.cnpg\.io/cluster}') == snip-pg ]]; then
      local primary
      primary=$(kube get pod -l cnpg.io/cluster=snip-pg,cnpg.io/instanceRole=primary \
        -o jsonpath='{.items[0].metadata.name}')
      [[ -n $primary ]] || return 1
      # Pod 안에서 postgres(peer 인증)로 읽는다. 비밀번호가 필요 없다.
      kube exec "$primary" -c postgres -- \
        psql -d snip -tAc "select version_num from alembic_version order by 1" \
        </dev/null | tr -d '\r' | paste -sd, -
      return
    fi
    kube exec snip-db-0 -c snip-db -- sh -c \
      'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select version_num from alembic_version order by 1"' \
      </dev/null | tr -d '\r' | paste -sd, -
    return
  fi
  docker compose exec -T db sh -c \
    'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select version_num from alembic_version order by 1"' \
    </dev/null | tr -d '\r' | paste -sd, -
}

healthy() {
  local _
  if [[ $RUNTIME == k8s ]]; then
    # readinessProbe 가 /healthz 를 본다. Ready 가 되어야 롤아웃이 끝난다.
    kube rollout status deploy/snip-api --timeout="$K8S_ROLLOUT_TIMEOUT" >&2 || return 1
    if kube get deploy/snip-click-writer >/dev/null 2>&1; then
      kube rollout status deploy/snip-click-writer --timeout="$K8S_ROLLOUT_TIMEOUT" >&2 || return 1
    fi
    return 0
  fi
  for _ in $(seq 1 "$HEALTH_RETRIES"); do
    if docker compose exec -T fastapi-app python -c \
      "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz')" </dev/null >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  return 1
}

# .env 의 APP_IMAGE 만 바꾼다. 권한(600)을 유지하도록 같은 폴더의 임시 파일을 거쳐 교체한다.
set_app_image() {
  local tmp
  tmp=$(mktemp "$DEPLOY_DIR/.env.XXXXXX")
  awk -v img="$1" 'BEGIN{done=0} /^APP_IMAGE=/{print "APP_IMAGE=" img; done=1; next} {print} END{if(!done) print "APP_IMAGE=" img}' \
    "$ENV_FILE" >"$tmp"
  chmod 600 "$tmp"
  mv "$tmp" "$ENV_FILE"
}

lock() {
  exec 9>"$LOCK_FILE"
  flock -w "$LOCK_WAIT" 9 || die 1 "다른 배포·롤백이 진행 중입니다 ($LOCK_FILE)."
}

# 앱 이미지를 교체한다. compose 는 .env 의 APP_IMAGE 를 읽고, k8s 는 Deployment 를 바꾼다.
swap_image() {
  if [[ $RUNTIME == k8s ]]; then
    kube set image deploy/snip-api migrate="$1" snip-api="$1" >&2
    # 클릭 저장 작업자도 같은 이미지다 (ops/k8s/app/base/click-writer.yaml). 없는 환경이면 건너뛴다.
    if kube get deploy/snip-click-writer >/dev/null 2>&1; then
      kube set image deploy/snip-click-writer click-writer="$1" >&2
    fi
  else
    docker compose up -d --no-deps fastapi-app </dev/null
  fi
}

app_logs() {
  if [[ $RUNTIME == k8s ]]; then
    kube logs deploy/snip-api --all-containers --tail 30
  else
    docker compose logs --tail 30 fastapi-app
  fi
}

append() { printf '%s\n' "$1" >>"$HISTORY"; }

cmd_history() {
  local n=${1:-10}
  [[ -f $HISTORY ]] || die 2 "이력이 없습니다: $HISTORY"
  tail -n "$n" "$HISTORY"
}

cmd_record_deploy() {
  [[ $# -eq 3 ]] || die 2 "사용법: $0 record-deploy <image> <commit> <build_number>"
  local image=$1 commit=$2 build=$3 head
  cd "$DEPLOY_DIR"
  head=$(db_revision) || die 1 "DB 리비전을 읽지 못했습니다."
  append "{\"ts\":\"$(now)\",\"type\":\"deploy\",\"image\":$(json_str "$image"),\"image_tag\":$(json_str "$(image_tag_of "$image")"),\"commit\":$(json_str "$commit"),\"build_number\":$(json_str "$build"),\"alembic_head\":$(json_str "$head")}"
  log "이력 기록: $(image_tag_of "$image") (alembic $head)"
}

cmd_rollback() {
  local tag="" dry_run=0 by="${SUDO_USER:-${USER:-unknown}}" reason=""
  while [[ $# -gt 0 ]]; do
    case $1 in
      --dry-run) dry_run=1 ;;
      --by) by=${2:?--by 값이 필요합니다}; shift ;;
      --reason) reason=${2:?--reason 값이 필요합니다}; shift ;;
      -*) die 2 "알 수 없는 옵션: $1" ;;
      *) [[ -z $tag ]] || die 2 "이미지 태그는 하나만 줄 수 있습니다."; tag=$1 ;;
    esac
    shift
  done
  [[ -n $tag ]] || die 2 "사용법: $0 rollback <image_tag> [--dry-run] [--by 이름] [--reason 사유]"
  [[ -f $HISTORY ]] || die 2 "이력이 없습니다: $HISTORY"

  cd "$DEPLOY_DIR"
  lock

  # 1) 이력에 배포 기록이 있는 태그만 허용한다 (임의 이미지로 바꾸지 못하게)
  local entry target target_head from from_tag cur_head
  entry=$(grep -F '"type":"deploy"' "$HISTORY" | grep -F "\"image_tag\":\"$tag\"" | tail -n1 || true)
  [[ -n $entry ]] || die 2 "배포 이력에 없는 태그입니다: $tag ('$0 history' 로 확인)"
  target=$(field image <<<"$entry")
  target_head=$(field alembic_head <<<"$entry")

  from=$(current_image)
  from_tag=$(image_tag_of "$from")
  [[ $from != "$target" ]] || die 2 "이미 $tag 가 실행 중입니다."

  # 2) 마이그레이션 보호: 대상이 배포될 때의 DB 리비전과 지금 DB 리비전이 같아야 한다.
  #    다르면 대상 코드가 기대하는 스키마와 지금 스키마가 다르다 (스키마는 되돌리지 않는다).
  cur_head=$(db_revision) || die 1 "DB 리비전을 읽지 못했습니다."
  if [[ $cur_head != "$target_head" ]]; then
    die 3 "마이그레이션 보호: 현재 DB 리비전($cur_head)과 $tag 배포 시 리비전($target_head)이 다릅니다. 자동 롤백하지 않습니다."
  fi

  log "롤백 계획: $from_tag → $tag (alembic $cur_head, 요청자 $by)"
  if [[ $dry_run -eq 1 ]]; then
    log "--dry-run: 검사를 모두 통과했습니다. 변경하지 않았습니다."
    return 0
  fi

  # 3) 이미지 준비. 서버에 이미 있으면 Docker Hub 에 접속하지 못해도 진행한다.
  #    (k8s 는 kubelet 이 imagePullSecret 으로 직접 받는다)
  if [[ $RUNTIME != k8s ]]; then
    docker pull -q "$target" >/dev/null 2>&1 || docker image inspect "$target" >/dev/null 2>&1 \
      || die 1 "이미지를 가져오지 못했습니다: $target"
  fi

  # 4) 교체 → 헬스 체크. 실패하면 원래 이미지로 되돌린다.
  local result
  set_app_image "$target"
  if swap_image "$target" && healthy; then
    result=success
    log "롤백 완료: $tag 정상 동작"
  else
    log "교체 또는 헬스 체크 실패. 원래 이미지($from_tag)로 되돌립니다."
    app_logs >&2 || true
    set_app_image "$from"
    if ! { swap_image "$from" && healthy; }; then
      log "경고: 원래 이미지($from_tag)도 헬스 체크에 실패했습니다. 직접 확인이 필요합니다."
    fi
    result=failed_reverted
  fi

  append "{\"ts\":\"$(now)\",\"type\":\"rollback\",\"image\":$(json_str "$target"),\"image_tag\":$(json_str "$tag"),\"from_image_tag\":$(json_str "$from_tag"),\"alembic_head\":$(json_str "$cur_head"),\"result\":\"$result\",\"by\":$(json_str "$by"),\"reason\":$(json_str "$reason")}"
  [[ $result == success ]] || exit 1
}

main() {
  local cmd=${1:-}
  shift || true
  case $cmd in
    history) cmd_history "$@" ;;
    rollback) cmd_rollback "$@" ;;
    record-deploy) cmd_record_deploy "$@" ;;
    *) die 2 "사용법: $0 {history [N] | rollback <image_tag> [--dry-run] [--by 이름] [--reason 사유] | record-deploy <image> <commit> <build_number>}" ;;
  esac
}

main "$@"
