# 알림 대응 Runbook

운영 알림(`prometheus/rules/*.yml`)이 왔을 때 확인하고 조치하는 순서다.
각 알림의 `runbook_url` 이 이 문서의 해당 절을 가리킨다.

명령은 팀 서버에서 실행한다. 대시보드는 Grafana **Snip / Snip API (운영)**.

## 공통: 먼저 볼 것

```bash
docker ps --filter name='^snip-(api|db)$' --format '{{.Names}}\t{{.Status}}\t{{.Image}}'   # 상태·재시작·이미지
docker logs --since 15m snip-api 2>&1 | grep '"level": "error"' | tail -20            # 최근 에러 로그
grep '^APP_IMAGE=' ~/snip-backend/.env                                                  # 현재 배포 이미지
~/snip-backend/deployctl.sh history 5                                                  # 최근 배포·롤백 이력
```

- 최근 배포가 원인으로 보이면 직전 태그로 롤백을 검토한다. 아래 "롤백" 절 참고.
- 에러 로그의 `request_id` 로 같은 요청의 다른 로그를 찾는다: Grafana Explore → Loki → `{container="snip-api"} |= "<request_id>"`.

### 롤백

```bash
cd ~/snip-backend
./deployctl.sh history                                    # 직전 정상 배포 태그(prod-<번호>) 확인
./deployctl.sh rollback prod-<번호> --dry-run              # 검사만 (이력·마이그레이션 보호)
./deployctl.sh rollback prod-<번호> --reason "<알림 이름·증상>"
```

- 종료 코드 `3`(마이그레이션 보호)이면 자동 롤백하지 않는다. 스키마가 바뀐 배포라 코드만 되돌리면 더 깨질 수 있다. 팀과 상의한다.
- 헬스 체크에 실패하면 스크립트가 원래 이미지로 되돌린다(종료 코드 `1`).
- **롤백은 다음 Jenkins 배포가 덮어쓴다.** 수정이 `main` → `deploy` 로 릴리스될 때까지 `deploy` push 를 멈춘다. 자세한 내용: [`ops/scripts/README.md`](../scripts/README.md)

## SnipApiDown

**의미:** Prometheus 가 1분 이상 snip-prod 의 API Pod 어느 것에서도 `/metrics` 를 읽지 못했다(또는 수집할 Pod 가 없다). API Pod 가 모두 내려갔거나, 응답하지 못하거나, 쿠버네티스 API 서버·모니터링 연결이 끊겼다. `kubectl -n snip-prod get pods -o wide` 로 Pod 와 노드 상태부터 본다.

**확인**
1. `docker ps -a --filter name='^snip-api$'` — 컨테이너가 꺼졌거나 재시작을 반복하는지
2. `docker logs --tail 100 snip-api` — 시작 실패(설정·환경변수 누락, 마이그레이션 오류) 여부
3. 서버에서 `curl -s localhost:8000/healthz` — API 자체는 살아 있는데 수집만 실패하는지
4. `docker network inspect snip_default --format '{{range .Containers}}{{.Name}} {{end}}'` — `snip-prometheus` 가 붙어 있는지

**조치**
- 컨테이너가 꺼져 있음: `cd ~/snip-backend && docker compose up -d --no-deps fastapi-app`
- 배포 직후 시작 실패: 직전 태그로 롤백한다 ("공통 → 롤백")
- API 는 정상, 수집만 실패: `cd ~/snip-monitoring && docker compose up -d prometheus` (운영 compose 를 다시 만들면 네트워크가 새로 생겨 연결이 끊길 수 있다)

이 알림이 울리는 동안 5xx·지연·클릭 저장 실패 알림은 보내지 않는다(inhibit).

## SnipHigh5xxRate

**의미:** 최근 2분간 5xx 응답이 전체의 5% 를 넘었다 (분당 3건 이상일 때만 판단).

**확인**
1. 대시보드 "상태 코드별 요청 수", "경로별 요청 수" — 특정 경로만인지 전체인지
2. `curl -s localhost:8000/healthz` — `"db": "degraded"` 면 DB 문제
3. 에러 로그의 `exc_type` 분포: `{container="snip-api", level="error"} | json` → `exc_type` 로 묶어 보기
   - `OperationalError` → DB 연결 문제 (아래 DB 항목)
   - 그 밖의 예외가 배포 직후부터 → 코드 문제
4. 메트릭 `snip_db_pool_connections_in_use` 가 `snip_db_pool_connections_max` 에 붙어 있는지 — 연결 고갈

**조치**
- DB 컨테이너 문제: `docker ps -a --filter name='^snip-db$'`, `docker logs --tail 100 snip-db` 확인 후 `cd ~/snip-backend && docker compose up -d db`
- 배포가 원인: 직전 태그로 롤백한다 ("공통 → 롤백")
- 연결 고갈 + 트래픽 급증: 지연 알림 항목 참고

## SnipRedirectLatencyHigh

**의미:** `GET /{code}` 의 p95 응답 시간이 5분 이상 300ms 를 넘었다. 리다이렉트는 사용자가 직접 기다리는 요청이다.

**확인**
1. 대시보드 "요청 수" — 트래픽이 평소보다 늘었는지
2. `snip_db_pool_connections_in_use` 가 최대치에 붙어 있는지 — 붙어 있으면 요청이 입구(동시 처리 제한)에서 기다리는 중
3. 같은 시간대에 분석 API 요청이 몰렸는지 — 무거운 집계 질의가 연결을 오래 쥐고 있을 수 있다
4. 서버 자원: `docker stats --no-stream snip-api snip-db`

**조치**
- 트래픽 급증이 원인이고 에러가 없으면 지켜본다. 부하테스트(`loadtest/`)를 운영에 돌리고 있지 않은지 확인한다 (부하테스트 대상은 개발 8888)
- 배포 직후부터라면 직전 태그로 롤백한다 ("공통 → 롤백")

## SnipAnalyticsLatencyHigh

**의미:** `GET /api/links/{linkId}/analytics` 의 p95 가 5분 이상 1초를 넘었다.

**확인**
1. 대시보드 "분석 집계 소요 시간" — 집계 질의 자체가 느린지(`snip_analytics_duration_seconds`), 대기 때문인지
2. 클릭 수가 많은 링크에 요청이 몰렸는지: `{container="snip-api"} | json | route="/api/links/{linkId}/analytics" | duration_ms > 1000` 의 `path`
3. DB 부하: `docker stats --no-stream snip-db`

**조치**
- 특정 링크의 클릭이 매우 많아 집계가 느린 것이면 장애가 아니라 성능 과제다. 이슈로 남긴다
- 리다이렉트 지연까지 함께 올라가면 리다이렉트 항목을 먼저 처리한다 (사용자 영향이 더 크다)

## SnipClickRecordFailures

**의미:** 리다이렉트는 성공했지만 클릭 이벤트가 DB 에 저장되지 않고 있다. 응답 코드에는 드러나지 않고 **통계가 조용히 누락**된다.

**확인**
1. `{container="snip-api", level="error"} |= "Failed to record click"` — 예외 종류(`exc_type`)와 메시지
2. DB 상태와 연결 사용량 (5xx 항목의 DB 확인과 같음)
3. 배포 직후부터라면 `clicks` 테이블 관련 마이그레이션이 적용됐는지: `docker compose -f ~/snip-backend/docker-compose.yml run --rm -T fastapi-app alembic current`

**조치**
- DB 문제면 DB 를 복구한다. 실패한 동안의 클릭은 되살릴 수 없으므로 장애 시간대를 기록해 둔다 (통계 해석 시 참고)
- 코드·스키마 문제면 직전 태그로 롤백한다 ("공통 → 롤백")

## SnipOpsAgentUnreachable

**의미:** Alertmanager 가 AI 분석 에이전트(`snip-ops-agent`)로 알림을 보내지 못했다. 이 알림만 에이전트를 거치지 않고 Discord webhook 으로 온다. **그 사이에 울린 장애 알림은 AI 보고 없이 Alertmanager 에만 있다.**

**확인**
1. 놓친 알림부터 본다: `docker exec snip-alertmanager amtool alert query --alertmanager.url=http://localhost:9093` — 지금 울리는 알림이 있으면 해당 절의 절차로 바로 대응한다
2. `cd ~/snip-monitoring && docker compose ps ops-agent` — 꺼졌거나 재시작을 반복하는지
3. `docker logs --tail 50 snip-ops-agent` — `설정 오류로 시작하지 않습니다` 면 `agent.env` · `secrets/ops_agent_token` 문제
4. `docker logs --since 15m snip-alertmanager 2>&1 | grep -i ops-agent` — 401(토큰 불일치) · 연결 거부 · 타임아웃 구분

**조치**
- 꺼져 있음: `docker compose up -d ops-agent`
- 설정 오류: `agent.env` 를 고친 뒤 `docker compose up -d ops-agent` (양식: `agent/agent.env.example`)
- 401: Alertmanager 와 에이전트가 같은 `secrets/ops_agent_token` 을 읽는지 확인하고 `docker compose up -d alertmanager ops-agent`
- 에이전트를 당장 살릴 수 없으면 알림을 Discord 로 직접 보내도록 되돌린다: `alertmanager/alertmanager.yml` 의 `route.receiver` 를 `discord` 로 바꾸고 `docker compose restart alertmanager`

복구되면 10분 안에 이 알림이 해결(resolved)로 바뀐다.

## SnipClickBacklog

**의미:** 클릭 큐(Redis Stream `snip:clicks`)에 저장되지 않은 클릭이 5분 넘게 5000건 이상 쌓여 있다. 리다이렉트는 정상이지만 통계가 늦다.

**확인**
1. `kubectl -n snip-prod get pods -l app.kubernetes.io/name=snip-click-writer -o wide` — Running 인가, 재시작이 반복되는가
2. `kubectl -n snip-prod logs deploy/snip-click-writer --tail 50` — `click writer step failed` 다음의 예외(DB 연결, 컬럼 없음 등)
3. Grafana: `snip_click_writer_batch_failures_total` 증가, `snip_click_stream_pending`

**조치**
- writer 가 죽어 있으면 재시작: `kubectl -n snip-prod rollout restart deploy/snip-click-writer`. 쌓인 클릭은 순서대로 저장된다(중복은 `event_id` 가 막는다).
- DB 쓰기 실패면 DB 부터 복구한다. 그동안 클릭은 큐에 남아 있다.
- Redis 메모리가 차면 API 는 클릭을 DB 에 바로 저장하는 방식으로 넘어간다(`snip_click_queue_total{result="fallback"}`).
- 급하면 큐를 끈다: `kubectl -n snip-prod set env deploy/snip-api CLICK_WRITE_MODE=direct` (쌓인 것은 writer 가 계속 저장한다).

## SnipDbReplicationLag

**의미:** DB 복제(CloudNativePG 클러스터 `snip-pg`)의 replica 가 primary 보다 30초 넘게 늦다. 통계 API(replica 에서 읽음)가 늦은 값을 보여 준다.

**확인**
1. `kubectl -n snip-prod get cluster snip-pg` — Ready, 인스턴스 수, 현재 primary
2. `kubectl -n snip-prod get pods -l cnpg.io/cluster=snip-pg -L cnpg.io/instanceRole -o wide` — 재시작 중인 replica, 노드
3. Grafana: `cnpg_pg_replication_lag` 를 Pod 별로, primary 쓰기량(`snip_click_writer_events_total` 증가율)

**조치**
- replica 하나가 계속 뒤처지면 다시 만든다: `kubectl -n snip-prod delete pod <replica Pod>` (오퍼레이터가 primary 에서 다시 복제한다). 동기 replica 가 하나 남아 있으면 쓰기는 계속된다.
- 노드 디스크가 찼으면 노드부터 정리한다 (local-path 볼륨은 노드 디스크를 쓴다).


## DB 백업에서 되살리기

경보가 아니라 사고 대응 절차다. 잘못된 쿼리 · 실수로 데이터가 지워졌을 때 쓴다.
**복제(replica)로는 되살릴 수 없다.** 지운 것도 replica 에 바로 복사되기 때문이다. 매일 04:00 백업(`ops/k8s/app/base/db-backup.yaml`, 7일치)으로 되돌린다.
백업 이후에 생긴 데이터(링크 · 클릭)는 사라진다. 팀과 상의한 뒤 진행한다.

**확인**
```bash
NS=snip-prod
kubectl -n $NS get cronjob snip-pg-backup      # LAST SCHEDULE: 마지막 백업 시각
kubectl -n $NS get jobs -l app.kubernetes.io/name=snip-pg-backup 2>/dev/null; kubectl -n $NS get jobs
kubectl -n $NS logs job/<최근 Job>             # "백업 완료: ..." 와 파일 목록
```

**되살리기**
```bash
NS=snip-prod

# 0. 지금 상태도 남겨 둔다 (되살리기가 잘못돼도 돌아올 수 있게)
kubectl -n $NS create job --from=cronjob/snip-pg-backup backup-before-restore
kubectl -n $NS wait --for=condition=complete job/backup-before-restore --timeout=600s

# 1. 백업 파일이 있는 노드에 작업용 Pod 를 띄운다
kubectl -n $NS apply -f - <<'POD'
apiVersion: v1
kind: Pod
metadata: {name: pg-restore}
spec:
  nodeSelector: {snip.io/backup: "true"}
  securityContext: {runAsNonRoot: true, runAsUser: 26, runAsGroup: 26}
  containers:
    - name: pg
      image: ghcr.io/cloudnative-pg/postgresql:16
      command: [sleep, "7200"]
      env:
        - {name: PGHOST, value: snip-pg-rw}
        - {name: PGDATABASE, value: snip}
        - {name: PGUSER, valueFrom: {secretKeyRef: {name: snip-pg-app, key: username}}}
        - {name: PGPASSWORD, valueFrom: {secretKeyRef: {name: snip-pg-app, key: password}}}
      volumeMounts: [{name: backup, mountPath: /backup}]
  volumes: [{name: backup, persistentVolumeClaim: {claimName: snip-pg-backup}}]
POD
kubectl -n $NS wait --for=condition=Ready pod/pg-restore --timeout=120s
kubectl -n $NS exec pg-restore -- ls -lh /backup          # 되돌릴 파일 고르기

# 2. API 를 멈추고, 큐에 남은 클릭이 저장될 때까지 기다린 뒤 click-writer 도 멈춘다
#    (복원 뒤에 남은 클릭이 없어진 링크를 가리키면 저장이 계속 실패한다)
kubectl -n $NS scale deploy/snip-api --replicas=0
MASTER=$(kubectl -n $NS exec snip-redis-0 -c sentinel -- redis-cli -p 26379 sentinel get-master-addr-by-name snip | head -1 | cut -d. -f1)
kubectl -n $NS exec "$MASTER" -c redis -- redis-cli xlen snip:clicks   # 0 이 될 때까지 반복
kubectl -n $NS scale deploy/snip-click-writer --replicas=0

# 3. 복원 (기존 테이블을 지우고 백업 내용으로 다시 만든다. 한 트랜잭션이라 실패하면 그대로)
kubectl -n $NS exec pg-restore -- pg_restore --clean --if-exists --no-owner --role=snip \
  --single-transaction -d snip /backup/snip-<시각>.dump

# 4. 링크 캐시를 비운다 (캐시에 백업 이후 상태가 남아 있으면 최대 5분간 어긋난다)
kubectl -n $NS exec "$MASTER" -c redis -- sh -c \
  "redis-cli --scan --pattern 'snip:link:*' | xargs -r redis-cli del"

# 5. 다시 켜고 정리
kubectl -n $NS scale deploy/snip-click-writer --replicas=2
kubectl -n $NS scale deploy/snip-api --replicas=4
kubectl -n $NS rollout status deploy/snip-api --timeout=420s
kubectl -n $NS delete pod pg-restore
```

- alembic 리비전이 백업 이후에 올라갔다면, API 가 켜질 때 initContainer(migrate)가 다시 올린다.
- 백업 실패는 아직 경보가 없다. 주 1회 위 "확인"으로 본다. kube-state-metrics(`ops/k8s/kube-state-metrics/`)를 Prometheus 가 수집하게 되면
  `time() - kube_cronjob_status_last_successful_time{namespace="snip-prod", cronjob="snip-pg-backup"} > 26 * 3600` 으로 경보를 만들 수 있다.

## 실험 경보의 AI 보고가 실험 환경을 못 볼 때 (#125)

**증상:** snip-chaos 경보 보고에 "snip-chaos 배포 이력이 없습니다", 도구 실패(403 · 연결 오류), 로그 0건이 보이거나, 근거가 운영 값(prod-* 태그 등)이다.

**확인:**
1. 보고 하단에 `조회 환경 snip-chaos` 가 있는지 — 없으면 경보에 `namespace` 라벨이 없다 (`prometheus/rules/snip-chaos.yml` 의 `labels.namespace`)
2. 권한 — `kubectl auth can-i list pods -n snip-chaos --as=system:serviceaccount:snip-prod:snip-ops-mcp` (no 면 `kubectl apply -f ops/k8s/ops-access/rbac.yaml`)
3. 로그 — `docker logs --since 10m snip-alloy 2>&1 | grep -i snip-chaos` (forbidden 이면 2 와 같은 조치, 대상은 `snip-alloy`)
4. 배포 이력 — `tail -3 ~/snip-backend/chaos-deploy-history.jsonl`. 비어 있으면 실험 이미지를 `kubectl set image` 로 바꾼 것 → 이후엔 `ops/chaos/set-image.sh`

**참고:** 이력이 없어도 분석은 계속된다 (현재 이미지만 근거로 씀). 운영 이력을 대신 쓰지 않는다.
