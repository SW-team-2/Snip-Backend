#!/usr/bin/env bash
# CloudNativePG 오퍼레이터 설치. 클러스터에 한 번만 실행한다.
#   bash ~/Snip-Backend/ops/k8s/cnpg/install.sh
# 실제 PostgreSQL 클러스터는 환경별로 ops/k8s/app/base/db.yaml(Cluster snip-pg)이 만든다.
# DB Pod 는 snip.io/db=true 노드에만 뜬다 (라벨: ops/k8s/cluster/README.md 의 "역할 라벨").
set -euo pipefail
CNPG_VERSION=1.30.2

log() { printf '\n\033[1;34m[cnpg]\033[0m %s\n' "$*"; }

n=$(kubectl get nodes -l snip.io/db=true -o name | wc -l)
(( n >= 3 )) || { echo "snip.io/db=true 노드가 ${n}개입니다. 인스턴스 3개를 서로 다른 노드에 두려면 3개가 필요합니다." >&2; exit 1; }

log "CloudNativePG $CNPG_VERSION"
kubectl apply --server-side -f \
  "https://raw.githubusercontent.com/cloudnative-pg/cloudnative-pg/release-${CNPG_VERSION%.*}/releases/cnpg-${CNPG_VERSION}.yaml"
kubectl rollout status deployment -n cnpg-system cnpg-controller-manager --timeout=180s
log "완료. 다음: ops/k8s/app/make-secret.sh <env> (snip-pg-app) → migrate-db.sh <env>"
