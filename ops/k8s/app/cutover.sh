#!/usr/bin/env bash
# docker compose → 쿠버네티스 전환 (환경 하나씩). 다운타임은 DB 복사 시간만큼(1~2분)이다.
#   ./cutover.sh dev     # snip-dev: Docker dev 를 멈추고 k8s 가 5003/5004 를 받는다
#   ./cutover.sh prod    # snip-prod: 5001/5002 (+ ~/snip-monitoring 의 Alloy·ops-mcp 를 k8s 로 전환)
#   IMAGE=... WEB_IMAGE=... ./cutover.sh prod   # 이미지를 직접 지정 (자동 선택이 틀렸을 때)
#
# 전제: 해당 namespace 에 Secret(snip-env, dockerhub)과 매니페스트가 이미 적용되어 Pod 가 Ready 이고
#       (병행 테스트), Jenkinsfile 에서 그 환경의 runtime 이 'k8s' 인 커밋이 머지되어 있다.
# 기존 Docker 컨테이너와 볼륨은 지우지 않고 멈추기만 한다 (되돌리기: 맨 아래 출력 참고).
set -euo pipefail
cd "$(dirname "$0")"

case ${1:-} in
  dev)  PROJECT=snip-dev; WEB=snip-dev-web; DBC=snip-dev-db; API_PORT=5003; WEB_PORT=5004; DEPLOY_DIR=$HOME/snip-backend-dev ;;
  prod) PROJECT=snip;     WEB=snip-web;     DBC=snip-db;     API_PORT=5001; WEB_PORT=5002; DEPLOY_DIR=$HOME/snip-backend ;;
  *) echo "사용법: $0 dev|prod" >&2; exit 2 ;;
esac
NS=snip-$1
APIC=$PROJECT-api
log() { printf '\n\033[1;34m[cutover %s]\033[0m %s\n' "$1" "$2"; }
k() { kubectl -n "$NS" "$@"; }

# Jenkins 배포·deployctl 롤백과 겹치지 않게 같은 잠금 파일을 잡는다.
exec 9>"$DEPLOY_DIR/.deploy.lock"
echo "배포 잠금 대기 중 ($DEPLOY_DIR/.deploy.lock)..."
flock -w 900 9 || { echo "다른 배포·롤백이 끝나지 않았습니다." >&2; exit 1; }

log 1/7 "사전 확인"
k get sts/snip-db deploy/snip-api deploy/snip-web >/dev/null
k rollout status sts/snip-db --timeout=30s
docker inspect "$APIC" "$DBC" "$WEB" >/dev/null
U=$(docker exec "$DBC" printenv POSTGRES_USER); D=$(docker exec "$DBC" printenv POSTGRES_DB)
# 이미지: Jenkins 가 이미 k8s 로 배포했으면(.env 에 DEPLOY_RUNTIME=k8s) k8s 쪽이 최신이다.
#         아니면 docker 쪽이 최신이다 (병행 테스트 이후 Jenkins 가 docker 로 배포했을 수 있다).
if [[ -z ${IMAGE:-} ]]; then
  if grep -q '^DEPLOY_RUNTIME=k8s$' "$DEPLOY_DIR/.env"; then
    IMAGE=$(k get deploy/snip-api -o jsonpath='{.spec.template.spec.containers[?(@.name=="snip-api")].image}')
  else
    IMAGE=$(docker inspect "$APIC" --format '{{.Config.Image}}')
  fi
fi
# web: 프론트엔드 Jenkins 는 .env 를 쓰지 않으므로 기본은 docker 쪽. k8s 로 먼저 배포됐다면 WEB_IMAGE 로 지정한다.
K8S_WEB_IMAGE=$(k get deploy/snip-web -o jsonpath='{.spec.template.spec.containers[?(@.name=="snip-web")].image}')
WEB_IMAGE=${WEB_IMAGE:-$(docker inspect "$WEB" --format '{{.Config.Image}}')}
echo "api 이미지: $IMAGE"
echo "web 이미지: $WEB_IMAGE   (참고: 지금 k8s snip-web 은 $K8S_WEB_IMAGE)"
MON_DIR=$HOME/snip-monitoring
if [[ $1 == prod ]]; then
  # 모니터링 compose 가 k8s 대응 버전으로 배포돼 있어야 전환할 수 있다.
  grep -q 'OPS_CONTAINER_BACKEND' "$MON_DIR/docker-compose.yml" \
    || { echo "$MON_DIR 에 k8s 대응 모니터링이 배포돼 있지 않습니다 (ops/k8s/ops-access/README.md)." >&2; exit 1; }
  [[ -s $MON_DIR/secrets/k8s_ops_mcp_token && -s $MON_DIR/secrets/k8s_ops_runner.kubeconfig ]] \
    || { echo "$MON_DIR/secrets 에 k8s 자격 증명이 없습니다 (make-credentials.sh)." >&2; exit 1; }
fi
read -rp "$NS 전환을 시작할까요? 다운타임이 생깁니다 [y/N] " ok; [[ $ok == y ]] || exit 1

log 2/7 "쓰기 중단: docker $APIC 정지, k8s snip-api 0개"
docker stop "$APIC" >/dev/null
k scale deploy/snip-api --replicas=0
k wait --for=delete pod -l app.kubernetes.io/name=snip-api --timeout=60s 2>/dev/null || true

log 3/7 "DB 최종 복사 (docker $DBC → k8s snip-db-0)"
docker exec "$DBC" pg_dump -U "$U" -d "$D" -Fc \
  | k exec -i snip-db-0 -c snip-db -- pg_restore -U "$U" -d "$D" --clean --if-exists --no-owner --single-transaction
Q="select (select count(*) from urls)||'/'||(select count(*) from clicks)||'/'||(select count(*) from users)||' '||(select string_agg(version_num, ',') from alembic_version)"
SRC=$(docker exec "$DBC" psql -U "$U" -d "$D" -tAc "$Q")
DST=$(k exec snip-db-0 -c snip-db -- psql -U "$U" -d "$D" -tAc "$Q")
echo "docker: $SRC   k8s: $DST   (urls/clicks/users alembic)"
[[ $SRC == "$DST" ]] || { echo "행 수가 다릅니다. 중단합니다 (되돌리기: docker start $APIC)." >&2; exit 1; }

log 4/7 "docker $WEB, $DBC 정지 (컨테이너·볼륨은 보관)"
docker stop "$WEB" "$DBC" >/dev/null

log 5/7 "k8s 에 호스트 포트 $API_PORT/$WEB_PORT 적용, 이미지 맞추기"
kubectl apply -k "overlays/$1"
k set image deploy/snip-api migrate="$IMAGE" snip-api="$IMAGE"
k set image deploy/snip-web snip-web="$WEB_IMAGE"
k scale deploy/snip-api --replicas=1
k rollout status deploy/snip-api --timeout=180s
k rollout status deploy/snip-web --timeout=120s

log 6/7 "배포 폴더 .env 를 k8s 모드로 표시 (deployctl.sh 용)"
for kv in "DEPLOY_RUNTIME=k8s" "K8S_NAMESPACE=$NS"; do
  key=${kv%%=*}
  if grep -q "^$key=" "$DEPLOY_DIR/.env"; then sed -i "s|^$key=.*|$kv|" "$DEPLOY_DIR/.env"; else echo "$kv" >> "$DEPLOY_DIR/.env"; fi
done

if [[ $1 == prod ]]; then
  log 6/7 "모니터링 전환: Alloy 는 k8s Pod 로그, ops-mcp 는 k8s API 를 본다"
  for kv in "OPS_CONTAINER_BACKEND=k8s" "SNIP_K8S_NAMESPACE=$NS"; do
    key=${kv%%=*}
    if grep -q "^$key=" "$MON_DIR/.env" 2>/dev/null; then sed -i "s|^$key=.*|$kv|" "$MON_DIR/.env"; else echo "$kv" >> "$MON_DIR/.env"; fi
  done
  (cd "$MON_DIR" && docker compose up -d alloy ops-mcp)
fi

log 7/7 "확인"
curl -fsS -o /dev/null -w "api  127.0.0.1:$API_PORT/healthz %{http_code}\n" "http://127.0.0.1:$API_PORT/healthz"
curl -sS  -o /dev/null -w "web  127.0.0.1:$WEB_PORT/       %{http_code}\n" "http://127.0.0.1:$WEB_PORT/"
k get pods
cat <<MSG

전환 완료. 되돌리기:
  kubectl -n $NS delete svc snip-api snip-web      # 호스트 포트 반납
  docker start $DBC $APIC $WEB
  sed -i 's/^DEPLOY_RUNTIME=.*/DEPLOY_RUNTIME=compose/' $DEPLOY_DIR/.env
  (prod) sed -i '/^OPS_CONTAINER_BACKEND=/d;/^SNIP_K8S_NAMESPACE=/d' $MON_DIR/.env && (cd $MON_DIR && docker compose up -d alloy ops-mcp)
  (k8s 에서 받은 쓰기는 docker DB 에 없다. 필요하면 위와 반대 방향으로 pg_dump/restore)
MSG
