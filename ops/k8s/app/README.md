# Snip 앱 매니페스트 (Kustomize)

```
base/                 db(StatefulSet+PVC), api(Deployment, initContainer 로 alembic), redis(리다이렉트 캐시), web(Deployment), Service
overlays/dev/         namespace snip-dev,  호스트 포트 8888(API, Gateway)/8081(웹), api 복제본 4
overlays/prod/        namespace snip-prod, 호스트 포트 8000(API, Gateway)/8080(웹), api 복제본 4
scale-out.sh          매니페스트 변경(Redis, 복제본 수, Pod 분산)을 지금 이미지 그대로 적용
cutover.sh            docker → k8s 전환 (기존 컨테이너 정지, DB 최종 복사, 호스트 포트 적용)
make-secret.sh        서버 .env → Secret snip-env   (비밀값은 Git 에 두지 않는다)
make-pull-secret.sh   서버 docker login → imagePullSecret dockerhub (hjkim18/snip-backend 가 비공개)
```

## 처음 적용 (병행 테스트 → 전환)
기존 docker 컨테이너가 호스트 포트를 쓰는 동안에는 overlay 를 그대로 적용하지 않는다. 테스트 포트로 띄운 뒤 `cutover.sh` 로 전환한다.
```bash
./make-secret.sh dev                 # ~/snip-backend-dev/.env
./make-pull-secret.sh snip-dev
kubectl kustomize overlays/dev | sed 's/nodePort: 8888/nodePort: 18888/; s/nodePort: 8081/nodePort: 18081/' | kubectl apply -f -
# ... 18888/18081 로 테스트 ...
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

## 인프라 확장 (설계: `docs/infra.md`)
로드 밸런서 → Redis Sentinel → 클릭 Write-behind → DB 복제 순서로 적용합니다. 단계마다 부하 테스트로 효과를 잽니다.

| 파일 | 내용 |
| --- | --- |
| `base/gateway.yaml` | Gateway · HTTPRoute · NginxProxy. 호스트 포트(8000/8888)는 nginx 가 받고, API Pod 들에 나눠 보낸다 |
| `base/redis.yaml` | Redis StatefulSet 3개(redis + sentinel). 캐시 · 클릭 큐 |
| `base/click-writer.yaml` | 클릭 큐를 묶어서 DB 에 저장하는 작업자 (API 와 같은 이미지) |
| `base/db.yaml` | CloudNativePG 클러스터 snip-pg (primary 1 + replica 2) + Service db |
| `base/db-backup.yaml` | 매일 04:00 pg_dump → 백업 노드(sogang015)에 7일치 보관. 되살리기는 RUNBOOK |
| `scale-out.sh` | 지금 이미지를 유지한 채 매니페스트 적용. DB 를 옮기기 전에는 DB 복제를 건너뜀 |
| `split-rendered.py` | `scale-out.sh` 가 쓰는 도우미. NginxProxy 를 먼저 적용하도록 나누고, DB 를 옮기기 전이면 DB 리소스 · 통계 replica 주소를 뺀다 (테스트: `python -m pytest ops/k8s/app/`) |
| `migrate-db.sh` | 단일 PostgreSQL → snip-pg 로 데이터 이전 (백업 · 행 수 비교 · Service 전환) |
| `stage.sh` | 부하 테스트 단계 전환(개발 환경) · 측정 데이터 채우기 |

### 적용 순서 (dev 먼저, 같은 순서로 prod)
```bash
# 0. 워커 참여 · 역할 라벨 (../cluster/README.md), 모니터링 RBAC · 토큰 (../../monitoring/README.md)
# 기준선 측정은 여기서 (loadtest/README.md 5장 ①). 아래부터는 API 가 4개가 된다
# 1. 로드 밸런서
bash ../gateway/install.sh                 # 한 번만
# 2~3. Redis Sentinel · Write-behind 가 들어간 백엔드 이미지를 먼저 배포한다 (main/deploy 머지 → Jenkins)
#      clicks.event_id 마이그레이션은 API 의 migrate 가 올린다
./scale-out.sh dev                         # Gateway · API 4 · Redis · click-writer (DB 복제는 건너뜀, CloudNativePG 없어도 됨)
# 4. DB 복제 (아직 적용하지 않음. 2026-12 측정은 ④까지)
bash ../cnpg/install.sh                    # 한 번만
./make-secret.sh dev                       # snip-pg-app 생성
./migrate-db.sh dev                        # 다운타임 수 분. 매일 백업(CronJob)도 이때 생긴다
./scale-out.sh dev                         # 이제 DB 복제까지 포함해 적용 (변경 없음이면 정상)
```

### 주의
- **`kubectl apply -k overlays/<env>`를 그대로 쓰지 않습니다.** overlay 의 이미지 태그는 처음 값이라 옛 버전으로 롤아웃됩니다.
- Gateway 로 넘어가는 순간(API Service 가 NodePort → ClusterIP) 호스트 포트를 잠깐 비웠다가 nginx 가 받습니다. 수 초 끊길 수 있습니다.
  dev 에서는 약 1분 걸렸습니다 (API 롤아웃 포함). prod 는 사용자가 적은 시간에 팀에 알리고 적용합니다.
- **NginxProxy 는 Gateway 보다 먼저 있어야 합니다.** Gateway 가 먼저 생기면 컨트롤러가 nginx 를 기본값(1개, 아무 노드, LoadBalancer)으로 만들고
  NginxProxy 를 반영하지 않습니다. 입구 노드에 nginx 가 없으면 `externalTrafficPolicy: Local` 때문에 **외부 요청이 끊깁니다**.
  `scale-out.sh` 는 NginxProxy 를 먼저 적용하고, 끝에 nginx 가 NginxProxy 와 다르면 경고합니다. 그때는
  `kubectl -n nginx-gateway rollout restart deploy nginx-gateway` 로 컨트롤러를 다시 시작하면 맞춰집니다 (2026-12-05 dev 에서 이렇게 고침).
- DB 를 옮기기 전에는 `scale-out.sh` 가 DB 리소스(`snip.io/part=db-cluster · db-service`)와 API 의 `DATABASE_READ_HOST` 를 **파일에서 빼고** 적용합니다.
  그래서 CloudNativePG 를 설치하지 않아도 됩니다 (`kubectl apply -l` 로 거르던 때는 CRD 가 없으면 실패했습니다).
- 단계별 성능 측정(부하 테스트)은 `./stage.sh lb|cache|full` 로 개발 환경의 기능을 켜고 끕니다. 절차: `loadtest/README.md` 5장.
  **기준선은 `scale-out.sh dev` 전에** 재야 합니다.
- 장애 실험 환경(snip-chaos) overlay 가 `snip-api` Service 의 nodePort 를 패치하고 있다면 NginxProxy 의 nodePort 패치로 바꿔야 합니다 (overlays/dev 참고).
- DB 연결: API 4 × 15 + click-writer 2 × 15 = 최대 90. snip-pg 의 `max_connections` 는 200 입니다.
