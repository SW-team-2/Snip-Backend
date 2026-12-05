#!/usr/bin/env bash
# 매니페스트 변경(Redis, API 복제본 수, Pod 분산)을 적용한다. 지금 돌고 있는 이미지는 그대로 둔다.
#   ./scale-out.sh dev
#   ./scale-out.sh prod
#
# overlays 의 images.newTag 는 처음 적용할 때의 기준값이라 오래됐다 (Jenkins 가 set image 로 바꾼다).
# 'kubectl apply -k' 를 그대로 쓰면 운영이 그 옛 태그로 롤아웃된다. 그래서 현재 이미지로 바꿔 넣고 적용한다.
#
# 캐시는 Redis 지원이 들어간 백엔드 이미지가 배포돼야 켜진다. 그 전에는 REDIS_URL 을 무시하고 지금처럼 동작한다.
set -euo pipefail
cd "$(dirname "$0")"

case ${1:-} in
  dev)  DEPLOY_DIR=$HOME/snip-backend-dev ;;
  prod) DEPLOY_DIR=$HOME/snip-backend ;;
  *) echo "사용법: $0 dev|prod" >&2; exit 2 ;;
esac
NS=snip-$1
log() { printf '\n\033[1;34m[scale-out %s]\033[0m %s\n' "$NS" "$*"; }
k() { kubectl -n "$NS" "$@"; }

# Jenkins 배포·deployctl 롤백과 겹치지 않게 같은 잠금 파일을 잡는다 (cutover.sh 와 같음).
exec 9>"$DEPLOY_DIR/.deploy.lock"
echo "배포 잠금 대기 중 ($DEPLOY_DIR/.deploy.lock)..."
flock -w 900 9 || { echo "다른 배포·롤백이 끝나지 않았습니다." >&2; exit 1; }

API_IMAGE=$(k get deploy/snip-api -o jsonpath='{.spec.template.spec.containers[?(@.name=="snip-api")].image}')
WEB_IMAGE=$(k get deploy/snip-web -o jsonpath='{.spec.template.spec.containers[?(@.name=="snip-web")].image}')
[[ $API_IMAGE == hjkim18/snip-backend:* && $WEB_IMAGE == hjkim18/snip-frontend:* ]] \
  || { echo "현재 이미지를 읽지 못했습니다: api=$API_IMAGE web=$WEB_IMAGE" >&2; exit 1; }
log "현재 이미지 유지: $API_IMAGE / $WEB_IMAGE"

RENDERED=$(mktemp)
FIRST=$(mktemp)
REST=$(mktemp)
trap 'rm -f "$RENDERED" "$FIRST" "$REST"' EXIT
kubectl kustomize "overlays/$1" \
  | sed -E "s#hjkim18/snip-backend:[^\"[:space:]]+#$API_IMAGE#; s#hjkim18/snip-frontend:[^\"[:space:]]+#$WEB_IMAGE#" \
  > "$RENDERED"

# DB 복제(base/db.yaml)는 데이터를 옮긴 뒤에만 적용한다. Service db 를 먼저 바꾸면 앱이 빈 DB 를 본다.
# 옮기기 전(Service db 가 아직 기존 StatefulSet 을 가리킴)에는 DB 관련 리소스와 통계 replica 주소를 빼고 적용한다.
# 파일에서 빼므로 CloudNativePG 를 설치하지 않아도 된다 (split-rendered.py).
SPLIT_ARGS=()
if [[ $(k get svc db -o jsonpath='{.spec.selector.cnpg\.io/cluster}' 2>/dev/null) != snip-pg ]]; then
  SPLIT_ARGS=(--skip-db)
  log "DB 는 아직 단일 PostgreSQL 입니다. DB 복제는 건너뜁니다 (옮기기: ./migrate-db.sh $1)"
fi
# NginxProxy(nginx 의 노드 · 개수 · Service 모양)를 Gateway 보다 먼저 적용한다. 이유는 split-rendered.py 참고.
python3 split-rendered.py "$RENDERED" "$FIRST" "$REST" "${SPLIT_ARGS[@]}"

log "바뀌는 내용 (kubectl diff)"
kubectl diff -f "$FIRST" -f "$REST" || true   # 차이가 있으면 종료 코드 1

read -r -p "적용할까요? [y/N] " answer
[[ $answer == y ]] || { echo "취소했습니다."; exit 0; }

kubectl apply -f "$FIRST"
kubectl apply -f "$REST"
log "롤아웃 대기"
k rollout status sts/snip-redis --timeout=300s
k rollout status deploy/snip-api --timeout=600s
k rollout status deploy/snip-click-writer --timeout=300s
# Gateway 의 nginx 는 컨트롤러가 만든다. 생길 때까지 잠깐 걸린다.
for _ in $(seq 1 30); do k get deploy/snip-gateway-nginx >/dev/null 2>&1 && break; sleep 2; done
k rollout status deploy/snip-gateway-nginx --timeout=180s
k get gateway snip-gateway

# nginx 가 NginxProxy 대로(입구 노드에 2개) 만들어졌는지 확인한다. 아니면 외부 요청이 끊길 수 있다.
want=$(k get nginxproxy snip-gateway -o jsonpath='{.spec.kubernetes.deployment.replicas}')
have=$(k get deploy/snip-gateway-nginx -o jsonpath='{.spec.replicas}')
selector=$(k get deploy/snip-gateway-nginx -o jsonpath='{.spec.template.spec.nodeSelector.snip\.io/ingress}')
if [[ $have != "$want" || $selector != true ]]; then
  printf '\033[1;31m[scale-out %s]\033[0m nginx 가 NginxProxy 와 다릅니다 (개수 %s/%s, 입구 노드 지정 %s).\n' \
    "$NS" "$have" "$want" "${selector:-없음}" >&2
  echo "  kubectl -n nginx-gateway rollout restart deploy nginx-gateway 로 컨트롤러를 다시 시작한 뒤 다시 확인하세요." >&2
fi
k get pods -o wide
