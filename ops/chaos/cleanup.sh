#!/usr/bin/env bash
# 실험 정리 (#81). 실험이 중간에 비정상 종료돼 정리를 못 했을 때 쓴다.
#   - 실험 사용자(CHAOS_USER 로 시작하는 이름, 기본 ops-chaos*)의 링크 · 클릭 · 사용자 삭제 — 모든 실행분
#   - 남은 k6 컨테이너(snip-chaos-k6*) 삭제
#   실험이 돌고 있으면(잠금, #134) 아무것도 하지 않고 멈춘다.
#   - snip-api 메모리 상한이 base(512Mi)와 다르거나 replicas 가 1 이 아니면 알려 준다 (c2 가 바꾼 값이 남았을 때)
# 실험 환경을 통째로 지우려면: kubectl delete ns snip-chaos  (PVC 삭제 정책이 Delete 라 데이터도 지워진다)
set -euo pipefail
# shellcheck source=lib.sh
source "$(dirname "$0")/lib.sh"

guard_target
chaos_lock cleanup.sh
for k6 in $(k6_leftovers); do
  docker rm -f "$k6" >/dev/null && log "k6 컨테이너를 지웠습니다: $k6"
done
limit=$(kc get deploy snip-api -o jsonpath='{.spec.template.spec.containers[0].resources.limits.memory}')
if [ "$limit" != 512Mi ]; then
  log "경고: snip-api 메모리 상한이 $limit 입니다. 되돌리기: kubectl -n $NAMESPACE set resources deploy/snip-api --limits=memory=512Mi"
fi
replicas=$(kc get deploy snip-api -o jsonpath='{.spec.replicas}')
if [ "$replicas" != 1 ]; then
  log "알림: snip-api replicas 가 $replicas 입니다 (c2 해결 적용 뒤 그대로일 수 있음). 되돌리기: kubectl -n $NAMESPACE scale deploy/snip-api --replicas=1"
fi
cleanup_data all
