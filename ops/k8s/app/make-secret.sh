#!/usr/bin/env bash
# 서버의 배포 폴더 .env 로 Secret snip-env 를 만들거나 갱신한다. 비밀값은 Git 에 두지 않는다.
#   ./make-secret.sh dev    # ~/snip-backend-dev/.env → snip-dev/snip-env
#   ./make-secret.sh prod   # ~/snip-backend/.env     → snip-prod/snip-env
#   ./make-secret.sh chaos  # ~/snip-backend-dev/.env → snip-chaos/snip-env (장애 실험, #81)
#     dev 설정을 그대로 쓰지만 DATABASE_URL 의 'db' 는 snip-chaos 안의 별도 DB 를 가리킨다.
# 배포 전용 키(APP_IMAGE, APP_PORT, COMPOSE_PROJECT_NAME, DEPLOY_RUNTIME, K8S_NAMESPACE)는 뺀다.
# 함께 만든다: snip-pg-app (CloudNativePG 의 DB 소유자 계정. kubernetes.io/basic-auth, base/db.yaml)
set -euo pipefail
case ${1:-} in
  dev)  ENV_FILE=${ENV_FILE:-$HOME/snip-backend-dev/.env} ;;
  prod) ENV_FILE=${ENV_FILE:-$HOME/snip-backend/.env} ;;
  chaos) ENV_FILE=${ENV_FILE:-$HOME/snip-backend-dev/.env} ;;
  *) echo "사용법: $0 dev|prod|chaos" >&2; exit 2 ;;
esac
NS=snip-$1
tmp=$(mktemp); trap 'rm -f "$tmp"' EXIT
grep -E '^[A-Z_][A-Z0-9_]*=' "$ENV_FILE" | grep -vE '^(APP_IMAGE|APP_PORT|COMPOSE_PROJECT_NAME|DEPLOY_RUNTIME|K8S_NAMESPACE)=' > "$tmp"
kubectl get ns "$NS" >/dev/null 2>&1 || kubectl create ns "$NS"
kubectl -n "$NS" create secret generic snip-env --from-env-file="$tmp" --dry-run=client -o yaml | kubectl apply -f -
echo "$NS/snip-env 키: $(cut -d= -f1 "$tmp" | paste -sd' ')"

# CloudNativePG(base/db.yaml)는 database/owner 가 snip 으로 고정이다. .env 의 계정이 같아야 앱이 그대로 접속한다.
val() { grep -E "^$1=" "$tmp" | tail -n1 | cut -d= -f2-; }
PG_USER=$(val POSTGRES_USER); PG_PASS=$(val POSTGRES_PASSWORD); PG_DB=$(val POSTGRES_DB)
if [[ $PG_USER != snip || $PG_DB != snip || -z $PG_PASS ]]; then
  echo "POSTGRES_USER/POSTGRES_DB 가 snip 이 아니거나 POSTGRES_PASSWORD 가 없습니다 (user=$PG_USER db=$PG_DB)." >&2
  echo "snip-pg-app 은 만들지 않았습니다. base/db.yaml 의 bootstrap.initdb 와 맞춰 주세요." >&2
  exit 1
fi
kubectl -n "$NS" create secret generic snip-pg-app --type=kubernetes.io/basic-auth \
  --from-literal=username="$PG_USER" --from-literal=password="$PG_PASS" --dry-run=client -o yaml | kubectl apply -f -
echo "$NS/snip-pg-app (basic-auth, username=$PG_USER)"

