#!/usr/bin/env bash
# NGINX Gateway Fabric (Gateway API 구현) 설치. 클러스터에 한 번만 실행한다.
#   bash ~/Snip-Backend/ops/k8s/gateway/install.sh
#
# 컨트롤러(nginx-gateway namespace)만 설치한다. 실제로 요청을 받는 nginx(데이터 플레인)는
# 환경별 Gateway(ops/k8s/app/base/gateway.yaml)를 적용하면 컨트롤러가 그 namespace 에 만든다.
# ingress-nginx 는 2026-03 에 유지보수가 끝나 쓰지 않는다.
set -euo pipefail
NGF_VERSION=v2.9.1          # Gateway API v1.7.0 기준
INGRESS_NODE=${INGRESS_NODE:-}   # 입구 노드(sogang004)의 쿠버네티스 노드 이름

log() { printf '\n\033[1;34m[gateway]\033[0m %s\n' "$*"; }

if [[ -z $INGRESS_NODE ]]; then
  INGRESS_NODE=$(kubectl get nodes -l node-role.kubernetes.io/control-plane -o jsonpath='{.items[0].metadata.name}')
fi
log "입구 노드: $INGRESS_NODE (사용자가 들어오는 163.239.77.77). 라벨 snip.io/ingress=true"
kubectl label node "$INGRESS_NODE" snip.io/ingress=true --overwrite

log "Gateway API CRD ($NGF_VERSION 기준)"
kubectl kustomize "https://github.com/nginx/nginx-gateway-fabric/config/crd/gateway-api/standard?ref=${NGF_VERSION}" \
  | kubectl apply -f -

log "NGINX Gateway Fabric CRD · 컨트롤러"
kubectl apply --server-side -f "https://raw.githubusercontent.com/nginx/nginx-gateway-fabric/${NGF_VERSION}/deploy/crds.yaml"
kubectl apply -f "https://raw.githubusercontent.com/nginx/nginx-gateway-fabric/${NGF_VERSION}/deploy/default/deploy.yaml"
kubectl -n nginx-gateway rollout status deploy --timeout=180s
kubectl get gatewayclass nginx
log "완료. 다음: ops/k8s/app/scale-out.sh <env> 로 Gateway 를 적용한다."
