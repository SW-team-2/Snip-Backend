#!/usr/bin/env bash
# 단일 PostgreSQL(StatefulSet snip-db) → CloudNativePG 클러스터(snip-pg, 복제 3개)로 옮긴다.
#   ./migrate-db.sh dev     # 먼저 개발 환경에서
#   ./migrate-db.sh prod
#
# 다운타임: API · click-writer 를 멈춘 동안(덤프 · 복원 시간, 수 분). Gateway 는 그동안 503 을 준다.
# 전제: cnpg/install.sh (오퍼레이터), make-secret.sh <env> (snip-pg-app), 노드 라벨 snip.io/db=true 3개.
#
#   1. 새 클러스터(snip-pg) 생성 · Ready 대기 (빈 DB)
#   2. API · click-writer 0개로
#   3. 기존 DB 를 파일로 백업(pg_dump) → 새 primary 에 복원(pg_restore)
#   4. 행 수 · alembic 리비전 비교. 다르면 Service 를 바꾸지 않고 앱을 기존 DB 로 다시 켠다
#   5. Service db 를 새 primary 로 전환 → 앱 다시 켜기
#   6. 기존 StatefulSet 은 0개로 줄이기만 한다 (PVC 유지. 되돌리기는 맨 아래 출력)
set -euo pipefail
cd "$(dirname "$0")"

case ${1:-} in
  dev)  DEPLOY_DIR=$HOME/snip-backend-dev ;;
  prod) DEPLOY_DIR=$HOME/snip-backend ;;
  *) echo "사용법: $0 dev|prod" >&2; exit 2 ;;
esac
NS=snip-$1
BACKUP_DIR=$HOME/snip-db-backups
DUMP=$BACKUP_DIR/$NS-$(date +%Y%m%d-%H%M%S).dump
PRIMARY_SELECTOR='cnpg.io/cluster=snip-pg,cnpg.io/instanceRole=primary'
log() { printf '\n\033[1;34m[migrate-db %s]\033[0m %s\n' "$NS" "$*"; }
die() { printf '\n\033[1;31m[migrate-db %s] 중단:\033[0m %s\n' "$NS" "$*" >&2; exit 1; }
k() { kubectl -n "$NS" "$@"; }

exec 9>"$DEPLOY_DIR/.deploy.lock"
echo "배포 잠금 대기 중 ($DEPLOY_DIR/.deploy.lock)..."
flock -w 900 9 || die "다른 배포·롤백이 끝나지 않았습니다."

log "1/6 사전 확인"
[[ $(k get svc db -o jsonpath='{.spec.selector.cnpg\.io/cluster}') != snip-pg ]] \
  || die "이미 옮겼습니다 (Service db 가 snip-pg 를 가리킵니다)."
kubectl get crd clusters.postgresql.cnpg.io >/dev/null || die "CloudNativePG 가 없습니다: ops/k8s/cnpg/install.sh"
k get secret snip-pg-app >/dev/null || die "Secret snip-pg-app 이 없습니다: ./make-secret.sh $1"
k get pod snip-db-0 >/dev/null || die "기존 DB Pod snip-db-0 이 없습니다."
API_REPLICAS=$(k get deploy/snip-api -o jsonpath='{.spec.replicas}')
WRITER_REPLICAS=$(k get deploy/snip-click-writer -o jsonpath='{.spec.replicas}' 2>/dev/null || echo 0)
mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"

log "2/6 새 클러스터 snip-pg 생성 (인스턴스 3개, 수 분)"
kubectl kustomize "overlays/$1" | kubectl apply -f - -l snip.io/part=db-cluster
k wait --for=condition=Ready cluster/snip-pg --timeout=900s
PRIMARY=$(k get pod -l "$PRIMARY_SELECTOR" -o jsonpath='{.items[0].metadata.name}')
[[ -n $PRIMARY ]] || die "새 클러스터의 primary 를 찾지 못했습니다."
k get pods -l cnpg.io/cluster=snip-pg -o wide

restart_app() {
  k scale deploy/snip-api --replicas="$API_REPLICAS"
  [[ $WRITER_REPLICAS == 0 ]] || k scale deploy/snip-click-writer --replicas="$WRITER_REPLICAS"
  k rollout status deploy/snip-api --timeout=420s
}

log "3/6 API · click-writer 중지 (여기부터 다운타임)"
k scale deploy/snip-api --replicas=0
[[ $WRITER_REPLICAS == 0 ]] || k scale deploy/snip-click-writer --replicas=0
k wait --for=delete pod -l 'app.kubernetes.io/name in (snip-api,snip-click-writer)' --timeout=120s || true

log "4/6 백업 → 복원"
k exec snip-db-0 -c snip-db -- sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$DUMP"
chmod 600 "$DUMP"
echo "백업: $DUMP ($(du -h "$DUMP" | cut -f1))"
# 복원은 postgres(슈퍼유저, Pod 안 peer 인증)로 하되 객체 소유자는 snip 으로 (--role).
if ! k exec -i "$PRIMARY" -c postgres -- \
    pg_restore -d snip --no-owner --role=snip --single-transaction --exit-on-error < "$DUMP"; then
  restart_app
  die "복원 실패. Service 는 그대로라 앱은 기존 DB 로 다시 켰습니다. 새 클러스터: kubectl -n $NS delete cluster snip-pg"
fi

count() {  # $1: pod, $2: container, $3: psql 접속 인자
  k exec "$1" -c "$2" -- sh -c "psql $3 -tAc \"select (select count(*) from users) || ',' || (select count(*) from urls) || ',' || (select count(*) from clicks) || ',' || (select string_agg(version_num, ',') from alembic_version)\""
}
OLD=$(count snip-db-0 snip-db '-U "$POSTGRES_USER" -d "$POSTGRES_DB"')
NEW=$(count "$PRIMARY" postgres '-d snip')
echo "users,urls,clicks,revision  기존: $OLD  새: $NEW"
if [[ $OLD != "$NEW" ]]; then
  restart_app
  die "행 수가 다릅니다. Service 는 그대로라 앱은 기존 DB 로 다시 켰습니다."
fi

log "5/6 Service db → 새 primary, 앱 다시 켜기"
kubectl kustomize "overlays/$1" | kubectl apply -f - -l snip.io/part=db-service
restart_app
[[ $WRITER_REPLICAS == 0 ]] || k rollout status deploy/snip-click-writer --timeout=180s

log "6/6 기존 DB 정지 (데이터 · PVC 는 남긴다)"
k scale sts/snip-db --replicas=0
k get pods -o wide
cat <<MSG

완료. 앱은 snip-pg 의 primary($PRIMARY)를 씁니다. 백업: $DUMP
확인: kubectl -n $NS get cluster snip-pg   (Ready, 인스턴스 3)

되돌리기 (기존 DB 로):
  kubectl -n $NS scale sts/snip-db --replicas=1 && kubectl -n $NS rollout status sts/snip-db
  kubectl -n $NS patch svc db --type=json -p '[{"op":"replace","path":"/spec/selector","value":{"app.kubernetes.io/name":"snip-db"}}]'
  kubectl -n $NS rollout restart deploy/snip-api deploy/snip-click-writer
  (전환 뒤 새로 쌓인 데이터는 기존 DB 에 없습니다)
안정되면 기존 DB 삭제: kubectl -n $NS delete sts/snip-db && kubectl -n $NS delete pvc data-snip-db-0
MSG
