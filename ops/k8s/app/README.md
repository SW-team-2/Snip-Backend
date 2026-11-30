# Snip 앱 매니페스트 (Kustomize)

```
base/                 db(StatefulSet+PVC), api(Deployment, initContainer 로 alembic), web(Deployment), Service
overlays/dev/         namespace snip-dev,  NodePort 5003/5004
overlays/prod/        namespace snip-prod, NodePort 5001/5002
overlays/chaos/       namespace snip-chaos (장애 실험), prod 이미지 + 빈 DB, API NodePort 5005, web 은 ClusterIP
cutover.sh            docker → k8s 전환 (기존 컨테이너 정지, DB 최종 복사, 호스트 포트 적용)
make-secret.sh        서버 .env → Secret snip-env   (비밀값은 Git 에 두지 않는다)
make-pull-secret.sh   서버 docker login → imagePullSecret dockerhub (hjkim18/snip-backend 가 비공개)
```

## 처음 적용 (병행 테스트 → 전환)
기존 docker 컨테이너가 호스트 포트를 쓰는 동안에는 overlay 를 그대로 적용하지 않는다. 테스트 포트로 띄운 뒤 `cutover.sh` 로 전환한다.
```bash
./make-secret.sh dev                 # ~/snip-backend-dev/.env
./make-pull-secret.sh snip-dev
kubectl kustomize overlays/dev | sed 's/nodePort: 5003/nodePort: 15003/; s/nodePort: 5004/nodePort: 15004/' | kubectl apply -f -
# ... 15003/15004 로 테스트 ...
./cutover.sh dev                     # Jenkinsfile 의 dev runtime 이 k8s 인 커밋이 main 에 머지된 뒤
```

## compose 와 같게 맞춘 것
- DB Service 이름 `db` → `DATABASE_URL` 그대로 사용
- 컨테이너 이름 `snip-api` / `snip-db` → Loki·MCP 의 `container="snip-api"` 쿼리 그대로 사용
- `no-new-privileges` → `allowPrivilegeEscalation: false`, `cap_drop: ALL` → `capabilities.drop: [ALL]`
- Jenkins 의 `alembic upgrade head` → api 의 initContainer `migrate`

## compose 와 다른 것
- readiness 는 `/healthz`(DB 포함), liveness 는 TCP 포트만 본다. DB 장애 때 API 가 재시작을 반복하지 않게.
- 롤링 업데이트(`maxUnavailable: 0`): 새 Pod 가 Ready 가 된 뒤 기존 Pod 를 내린다.

## DB 데이터 옮기기 (docker → k8s)
```bash
U=$(docker exec snip-dev-db printenv POSTGRES_USER); D=$(docker exec snip-dev-db printenv POSTGRES_DB)
kubectl -n snip-dev scale deploy/snip-api --replicas=0
docker exec snip-dev-db pg_dump -U "$U" -d "$D" -Fc \
  | kubectl -n snip-dev exec -i snip-db-0 -c snip-db -- pg_restore -U "$U" -d "$D" --clean --if-exists --no-owner --single-transaction
kubectl -n snip-dev scale deploy/snip-api --replicas=1
```
