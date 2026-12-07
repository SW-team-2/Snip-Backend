#!/usr/bin/env bash
# 실험 환경(snip-chaos) API 이미지 교체 + 배포 이력 기록 (#125).
#
#   ./set-image.sh <dev-N | 이미지 전체 이름> [--reason 사유]
#     예: ./set-image.sh dev-57                       해결 이미지로 (MODE=after 전)
#         ./set-image.sh dev-56 --reason rollback     사람이 되돌릴 때 (kubectl rollout undo 는 기록이 남지 않는다)
#
# snip-api · migrate 컨테이너 이미지를 바꾸고 rollout 을 기다린 뒤, 결과를 실험용 배포 이력에 한 줄 쓴다.
# 이력은 ops-mcp 가 snip-chaos 경보 분석 때 get_deployment_history 로 읽는다 (AI 가 "직전 배포" 를 근거로 쓴다).
# 형식은 운영 deploy-history.jsonl(ops/scripts/deployctl.sh)과 같고 from_image_tag · result · by · reason 을 더한다.
#   {"ts","type":"deploy","image","image_tag","commit","build_number","alembic_head",
#    "from_image_tag","result","by","reason"}
# commit 은 이미지만으로 알 수 없어 빈 값이다. rollout 이 실패해도 result=failed 로 기록한다.
#
# 변수: CHAOS_HISTORY (기본 ~/snip-backend/chaos-deploy-history.jsonl, 모니터링 compose 가 ops-mcp 에 마운트),
#       ROLLOUT_TIMEOUT (기본 420s)
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

CHAOS_HISTORY="${CHAOS_HISTORY:-$HOME/snip-backend/chaos-deploy-history.jsonl}"
ROLLOUT_TIMEOUT="${ROLLOUT_TIMEOUT:-420s}"

usage() { die "사용법: $0 <dev-N | 이미지> [--reason 사유]"; }

# deployctl.sh 와 같은 규칙: \ 와 " 를 이스케이프하고 제어 문자는 공백으로
json_str() {
  local s=${1//\\/\\\\}
  s=${s//\"/\\\"}
  printf '"%s"' "$(printf '%s' "$s" | tr '\000-\037' ' ')"
}

image_tag_of() { local name=${1##*/}; [[ $name == *:* ]] && printf '%s' "${name#*:}" || printf 'unknown'; }

# 실험 DB 에 적용된 alembic 리비전 (여러 개면 쉼표). 읽지 못하면 빈 값.
alembic_head() {
  echo "select version_num from alembic_version order by 1" | db_psql 2>/dev/null | paste -sd, - || true
}

main() {
  local arg="" reason=""
  while [ $# -gt 0 ]; do
    case "$1" in
      --reason) [ $# -ge 2 ] || usage; reason=$2; shift 2 ;;
      -*) usage ;;
      *) [ -z "$arg" ] || usage; arg=$1; shift ;;
    esac
  done
  [ -n "$arg" ] || usage

  guard_target
  chaos_lock "set-image.sh $arg"   # 실험 중에는 이미지를 바꾸지 않는다 (#134)
  local from image
  from=$(api_image)
  [ -n "$from" ] || die "deploy/snip-api 를 찾지 못했습니다 ($NAMESPACE)"
  case "$arg" in
    */* | *:*) image=$arg ;;
    *) image="${from%:*}:$arg" ;;                      # 태그만 주면 지금 이미지의 저장소를 쓴다
  esac
  [ "$image" != "$from" ] || die "이미 $image 가 실행 중입니다"

  local tag build result=success
  tag=$(image_tag_of "$image")
  build=""
  [[ $tag =~ ^[a-z]+-([0-9]+)$ ]] && build=${BASH_REMATCH[1]}

  log "$NAMESPACE snip-api: $(image_tag_of "$from") → $tag"
  kc set image deploy/snip-api snip-api="$image" migrate="$image" >&2
  if ! kc rollout status deploy/snip-api --timeout="$ROLLOUT_TIMEOUT" >&2; then
    result=failed
    log "rollout 실패. 이력에는 failed 로 남긴다 (되돌리기: $0 $(image_tag_of "$from") --reason rollback)"
  fi

  mkdir -p "$(dirname "$CHAOS_HISTORY")"
  printf '%s\n' "{\"ts\":\"$(now_iso)\",\"type\":\"deploy\",\"image\":$(json_str "$image"),\"image_tag\":$(json_str "$tag"),\"commit\":\"\",\"build_number\":$(json_str "$build"),\"alembic_head\":$(json_str "$(alembic_head)"),\"from_image_tag\":$(json_str "$(image_tag_of "$from")"),\"result\":\"$result\",\"by\":$(json_str "${SUDO_USER:-${USER:-unknown}}"),\"reason\":$(json_str "$reason")}" >>"$CHAOS_HISTORY"
  log "이력 기록: $CHAOS_HISTORY ($tag, $result)"
  [ "$result" = success ]
}

main "$@"
