#!/usr/bin/env bash
# 시나리오 데이터 정리 (#31). 시나리오가 중간에 비정상 종료돼 정리를 못 했을 때 쓴다.
#   - 시나리오 사용자(SCENARIO_USER, 기본 ops-scenario)의 링크 · 클릭 · 사용자 삭제
#   - 남은 k6 컨테이너, 시나리오 1 의 버그 이미지(*-s1, 실행 중이 아닌 것만) 삭제
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

[ -f "$DEPLOY_DIR/.env" ] || die "운영 배포 폴더가 아닙니다: $DEPLOY_DIR"
if docker inspect snip-scenario-k6 >/dev/null 2>&1; then
  docker rm -f snip-scenario-k6 >/dev/null && log "k6 컨테이너를 지웠습니다"
fi
running=$(current_image)
# 지울 이미지가 없으면 grep 이 1 을 내므로 || true (pipefail 로 스크립트가 여기서 끝나지 않게)
{ docker images --format '{{.Repository}}:{{.Tag}}' | grep -- '-s1$' || true; } | while read -r img; do
  if [ "$img" = "$running" ]; then
    log "경고: 버그 이미지가 실행 중입니다: $img (cd $DEPLOY_DIR && ./deployctl.sh rollback <이전 태그>)"
  else
    docker rmi "$img" >/dev/null && log "버그 이미지를 지웠습니다: $img"
  fi
done
cleanup_data
