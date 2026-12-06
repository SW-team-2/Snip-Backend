# 인프라 확장 및 성능 개선

단일 서버(API 1 · DB 1)였던 Snip 을 서버 5대의 쿠버네티스 클러스터로 넓히고, 같은 조건의 부하 테스트로 전후를 비교한다.
이 문서는 **결정된 설계**와 진행 상황을 적는다. 실행 방법은 각 폴더의 README 에 있다 (적용 순서: `ops/k8s/app/README.md`).

| 영역 | 결정 | 한 줄 이유 |
| --- | --- | --- |
| 로드 밸런서 | Gateway API + NGINX Gateway Fabric | 요청을 API Pod 에 직접 나눠 주는 L7 로드 밸런서. ingress-nginx 는 2026-03 유지보수 종료 |
| DB | **복제** (CloudNativePG, primary 1 + replica 2, 자동 failover) | 데이터가 한 대에 충분히 들어가고, 샤딩은 조회 키가 둘(코드·사용자)이라 맞지 않음 |
| 백업 | 매일 `pg_dump` (백업 노드에 7일치) | 복제는 실수로 지운 데이터도 복사하므로 백업을 대신하지 못함 |
| 캐시 | Redis Sentinel (master 1 + replica 2 + sentinel 3) | 캐시 용량이 작아 Cluster(샤딩)는 불필요. 장애 시 자동 승격 |
| 읽기 캐싱 | Cache-aside + 삭제 시 무효화 | 리다이렉트(요청의 90%)의 DB 조회 제거 |
| 클릭 저장 | **Write-behind** (Redis Stream → 묶어서 INSERT) | 리다이렉트마다 일어나던 DB INSERT 가 실제 병목 |

---

## 서버 구성

![URL 리디렉션 설계: 사용자 → 로드 밸런서 → 웹 서버 여러 대 → 캐시 · 데이터베이스](../loadtest/snip.drawio.png)

위 그림이 목표 구조이고, 그대로 구현했다: 로드 밸런서 = Gateway(nginx), 웹 서버 = API Pod 4개, 캐시 = Redis 3대(Sentinel), 데이터베이스 = PostgreSQL 3대(복제).
그림에 없는 것이 두 가지 더 있다. 클릭을 Redis 에 모았다가 묶어 저장하는 **click-writer**(Write-behind), 그리고 통계만 replica 에서 읽는 **읽기 분리**다. 실제 배치는 아래 표와 그림.

추가 IP 를 받을 수 없으므로 입구는 기존 주소 **`163.239.77.77:8000`(sogang004)** 하나다.

| 서버 | 역할 | 올라가는 것 |
| --- | --- | --- |
| **sogang004** (163.239.77.77) | 컨트롤 플레인 · 입구 · 모니터링 | 쿠버네티스 API 서버, Gateway(nginx) Pod, 모니터링(Docker: Prometheus · Loki · Grafana · ops-agent) |
| **sogang011** | 워커 | API, DB 인스턴스, Redis + Sentinel |
| **sogang013** | 워커 | API, DB 인스턴스, Redis + Sentinel |
| **sogang014** | 워커 | API, DB 인스턴스, Redis + Sentinel |
| **sogang015** | 워커 | API, DB 백업 파일 |
| **sogang012** | 클러스터 밖 | Jenkins, **k6 부하 생성** (부하를 보내는 서버가 받는 쪽에 섞이지 않게) |

click-writer(2개) · 프론트(1개)는 노드를 정하지 않고 워커에 고르게 퍼진다.

```
사용자 ─▶ 163.239.77.77:8000 (sogang004)          프론트는 :8080 으로 따로 (Gateway 를 거치지 않음)
            │  NodePort, externalTrafficPolicy: Local (방문자 IP 유지)
            ▼
        [Gateway: nginx] ── L7 로드 밸런싱 ──┬──────────┬──────────┬──────────┐
                                            ▼          ▼          ▼          ▼
                                        [api]011   [api]013   [api]014   [api]015
                                            │ 조회: Redis 먼저 (cache-aside)
                                            │ 클릭: Redis Stream 에 적재 (write-behind)
                    ┌───────────────────────┴─────────────────────┐
                    ▼                                             ▼
   Redis Sentinel (011 · 013 · 014)                   PostgreSQL (CloudNativePG)
   master 1 + replica 2, sentinel 3                   primary 1 + replica 2 (011 · 013 · 014)
                    │                                   ▲ primary: 리다이렉트 · 생성 · 삭제 · 목록
                    └──▶ [click-writer] 워커 2곳 ───────┘ replica: 통계(analytics)
                          1초마다 묶어서 INSERT              │ 매일 04:00 pg_dump
                                                             ▼
                                                     백업 파일 (015, 7일치)
```

- 같은 종류의 Pod 는 **서로 다른 노드**에 둔다 (DB · Redis 는 필수 anti-affinity, API · click-writer 는 topologySpreadConstraints).
- 워커에 역할 라벨을 붙여 배치를 고정한다: `snip.io/db=true`(011 · 013 · 014), `snip.io/redis=true`(011 · 013 · 014), `snip.io/backup=true`(015). sogang004 에는 `snip.io/ingress=true`.
- sogang004 에는 앱 Pod(API · click-writer · 프론트)를 **가능하면** 두지 않는다(preferred). 평소에는 워커에만 뜨고, 워커가 여럿 죽었을 때만 sogang004 에라도 띄워 서비스를 유지한다. 컨트롤 플레인 보호보다 가용성을 택했다.

### 환경 분리
운영(`snip-prod`)과 개발(`snip-dev`)은 namespace 로 나누고, **Gateway 도 환경마다 하나씩** 둔다 (nginx 가 환경마다 2개, sogang004 에 모두 4개).
Gateway 하나를 같이 쓰면 nginx 가 절반으로 줄지만, 개발 설정을 고치다 운영 입구까지 끊길 수 있다. 메모리 조금보다 운영 격리를 택했다.

### 남는 단일 장애점 (IP 제약)
- **입구**: 사용자가 들어오는 IP 가 sogang004 하나라, 이 서버가 죽으면 서비스에 닿을 수 없다. 남는 IP 가 있으면 keepalived 가상 IP 로 이중화할 수 있지만 받을 수 없어 범위에서 뺐다.
- **컨트롤 플레인**: 1대. 죽어도 이미 떠 있는 Pod 는 계속 돌지만, 배포 · 재배치는 멈춘다.

---

## 1. Kubernetes 환경 적용
- [x] kubeadm 클러스터 구성 (sogang004, `ops/k8s/cluster/`)
- [x] 운영 · 개발을 Deployment / StatefulSet 으로 전환 (`ops/k8s/app/`)
- [x] Pod 리소스 요청 · 상한, readiness / liveness 설정
- [x] 워커 참여 스크립트 (`ops/k8s/cluster/join-worker.sh`)
- [x] 모니터링을 Pod 단위로 수집 (Prometheus: API 서버 pods/proxy, Alloy: pods/log). 노드가 늘면 NodePort 한 곳으로는 지표가 섞이고 워커의 로그가 빠지기 때문. 개발 환경은 job 이름에 `-dev` 를 붙여 운영 경보와 섞이지 않게 수집
- [ ] **서버 적용**: 워커 4대 참여, 역할 라벨

## 2. 로드 밸런서 적용
**구성:** NGINX Gateway Fabric 을 설치하고 환경(namespace)마다 Gateway 를 하나씩 둔다. HTTPRoute 가 모든 경로를 `snip-api` 로 보낸다.
프론트(`snip-web`)는 Gateway 를 거치지 않고 지금처럼 NodePort(8080/8081)로 받는다. Pod 가 1개라 나눌 대상이 없고, 바꾸면 프론트 주소 · CORS 설정까지 손대야 하기 때문이다.

| 항목 | 결정 | 이유 |
| --- | --- | --- |
| 분산 방식 | nginx 가 API Pod 엔드포인트로 직접 분산 (round robin) | kube-proxy(L4) 와 달리 요청 단위로 고르게 나뉘고, 응답 실패 Pod 를 빼고 보낸다 |
| 입구 | Gateway Service 를 NodePort 8000/8888 로 열고 `externalTrafficPolicy: Local` | 방문자 IP 를 유지해야 순 방문자 집계와 IP 별 요청 제한이 맞다. Local 이므로 nginx Pod 는 sogang004 에 둔다(`snip.io/ingress`) |
| 방문자 IP 전달 | nginx 가 `X-Forwarded-For` 를 붙이고, API 는 `FORWARDED_ALLOW_IPS=10.244.0.0/16`(Pod 대역) | 이 값이 없으면 모든 방문자가 nginx IP 하나로 보인다 |
| IP 별 요청 제한 | 앱에서 처리 (#75, 기본 꺼짐) | 실험에서 적용 전후를 비교하기로 했으므로 Gateway 에 두지 않는다. **한계:** 상태를 Pod 메모리에 두므로 API 4개면 Pod 마다 따로 센다(한도가 사실상 최대 4배, 404 대입 탐지도 나뉨). 켜려면 상태를 Redis 로 옮기는 후속 작업이 필요하다 |

- [x] NGINX Gateway Fabric 설치 스크립트, Gateway · HTTPRoute · NginxProxy 작성 (`ops/k8s/gateway/`, `base/gateway.yaml`)
- [x] 기존 NodePort(8000/8888)를 Gateway 로 넘기기 (API Service 는 ClusterIP 로)
- [ ] **서버 적용** 후 확인: 방문자 IP 가 API 로그에 그대로 찍히는지(`X-Forwarded-For`), Pod 별 요청 분포 (Grafana: `sum by (pod) (rate(snip_http_requests_total[1m]))`)

## 3. DB 복제 적용
처음 계획은 샤딩이었으나 **복제로 바꿨다.**

| | 샤딩 | 복제 (선택) |
| --- | --- | --- |
| 우리 데이터 | 링크 약 1만, 클릭 약 50만 건. 한 대에 충분히 들어간다 | |
| 조회 키 | 리다이렉트는 **코드**, 목록은 **사용자** 기준이라 어느 키로 나눠도 한쪽은 모든 샤드를 뒤져야 한다 | 그대로 |
| 얻는 것 | 쓰기 분산 (쓰기 부하는 write-behind 로 따로 줄인다) | 읽기 분산 + **primary 장애 시 자동 failover** |

**구성:** CloudNativePG 오퍼레이터의 `Cluster` (인스턴스 3, 노드당 하나, local-path 볼륨).

| 항목 | 결정 | 이유 |
| --- | --- | --- |
| 복제 방식 | 스트리밍 복제, **동기 1개**(`synchronous: {method: any, number: 1, dataDurability: preferred}`) | replica 2개 중 하나에 기록된 뒤 커밋 → replica 가 하나라도 살아 있으면 failover 해도 커밋된 데이터는 잃지 않는다(RPO 0) |
| replica 가 모두 죽으면 | 동기 확인을 잠시 풀고 쓰기를 계속한다 (`preferred`) | 링크 생성 · 삭제가 멈추지 않게 가용성을 택했다. 그 상태에서 primary 까지 죽으면 마지막 커밋 일부를 잃을 수 있다(서버 3대가 연달아 죽는 경우) |
| 앱 접속 주소 | 기존 이름 **`db`** 를 유지하고, 그 Service 가 현재 primary 를 가리키게 한다 | `DATABASE_URL`(Secret)을 바꾸지 않아도 되고, 문제가 생기면 `db` 를 옛 DB 로 되돌리기만 하면 롤백된다. 오퍼레이터가 만드는 `snip-pg-rw` 와 같은 곳을 가리킨다 |
| 읽기 분리 | **통계(analytics)만 replica**(`DATABASE_READ_HOST=snip-pg-ro`). 리다이렉트 · 생성 · 삭제 · 목록은 primary | 복제는 수 ms 늦는다. 목록을 replica 로 보내면 "방금 만든 링크가 목록에 없음"이 생긴다. 통계는 수 초 늦어도 되고 가장 무거운 집계다 |
| 읽기 주소 설정 | 호스트 이름만 (`DATABASE_READ_HOST`). 계정 · 비밀번호는 `DATABASE_URL` 을 그대로 쓴다 | 비밀번호를 한 곳에만 둔다 |
| replica 장애 | 통계도 primary 에서 읽는다 (30초 동안 replica 를 다시 시도하지 않음) | 통계가 깨지지 않게. 옮기기 전에도 같은 설정으로 안전하다 |
| 마이그레이션 | API 의 initContainer(alembic)가 `db`(= primary)로 실행 | 지금과 같은 방식 |
| 백업 | 매일 04:00 `pg_dump` CronJob → 백업 노드(015)의 볼륨에 7일치 (`base/db-backup.yaml`) | 오브젝트 스토리지가 없어 오퍼레이터 백업(시점 복구) 대신. DB 노드가 아닌 곳에 두어 함께 사라지지 않게. 되살리기: `ops/monitoring/RUNBOOK.md` |
| 바뀌는 연동 | `deployctl.sh` 의 DB 리비전 확인, MCP `get_pod_status`, Alloy 로그 라벨이 `snip-db-0` 을 가리킴 → primary Pod(`cnpg.io/instanceRole=primary`)로 변경 | |

**데이터 이전(`ops/k8s/app/migrate-db.sh`, 다운타임 수 분)**
1. 새 클러스터를 만들고 Ready 대기 (빈 DB)
2. API · **click-writer** 를 0개로 (click-writer 도 멈춰야 이전 중에 옛 DB 에 쓰지 않는다)
3. 기존 DB 를 `pg_dump` 로 파일 백업(`~/snip-db-backups`) → 새 primary 에 복원
4. 표마다 행 수 · alembic 리비전 비교. **다르면 자동으로 옛 DB 로 앱을 다시 켠다**
5. `db` 를 새 primary 로 바꾸고 앱을 켠다. 옛 StatefulSet 은 0개로 줄이기만 한다(되돌리기 가능)

- [x] CloudNativePG 설치 스크립트, `Cluster` 작성 (`ops/k8s/cnpg/`, `base/db.yaml`)
- [x] 데이터 이전 스크립트 (전환 전 `pg_dump` 백업 포함)
- [x] 앱: 통계 API 만 replica 에서 읽기
- [x] 매일 백업 CronJob, 되살리기 절차
- [ ] **서버 적용**: dev 먼저 이전 → prod
- [ ] failover 확인: primary Pod 삭제 → 승격 시간(RTO) 측정

## 4. 캐싱 시스템 적용
**구성:** Redis StatefulSet 3개(각 Pod 에 redis + sentinel 컨테이너), sentinel quorum 2. 앱은 sentinel 에 master 주소를 물어서 접속한다(redis-py `Sentinel`).

### 읽기 캐시: 링크 조회
| 상황 | 전략 | 동작 |
| --- | --- | --- |
| 리다이렉트 | **Cache-aside** | Redis 조회 → 없으면 DB 조회 후 앱이 넣음 (TTL 5분) |
| 링크 생성 | Write-around | 캐시에 넣지 않음. 첫 방문 때 채움 |
| 링크 삭제 | 쓰기 후 무효화 | DB 커밋 **뒤** 키 삭제 (먼저 지우면 그 사이 조회가 옛 값을 다시 채움) |
| 만료 | 캐시에 `expires_at` 저장 | 요청마다 다시 판단 → TTL 과 무관하게 제때 410 |
| 없는 코드 | 저장 안 함 | 무작위 코드 대입이 Redis 를 채우지 못하게 |
| Redis 장애 | DB 로 계속 동작 (fail-open), 10초간 Redis 건너뜀 | 캐시가 죽어도 서비스는 산다 |

남는 불일치: 삭제와 조회가 동시에 일어나면 최대 TTL(5분)까지 삭제 전 값이 보일 수 있다. 링크 수정 기능이 없어 이 경우뿐이다.

### 쓰기: 클릭 저장 (Write-behind)
```
리다이렉트 ─XADD─▶ Redis Stream snip:clicks ─XREADGROUP─▶ click-writer ─묶어서 INSERT─▶ DB(primary) ─▶ XACK
```

| 항목 | 결정 | 이유 |
| --- | --- | --- |
| 적재 | API 가 device · browser · visitor_hash 를 계산해 Stream 에 넣음 (원본 IP 는 넣지 않음) | 개인정보를 Redis 에 남기지 않는다 |
| 저장 | click-writer Deployment 2개, 소비자 그룹. 최대 500건 또는 1초마다 한 번에 INSERT | INSERT 를 묶어 DB 왕복 · 커밋 수를 줄인다 |
| 중복 방지 | `clicks.event_id`(Stream ID) UNIQUE + `ON CONFLICT DO NOTHING` | INSERT 후 ACK 전에 죽으면 다시 처리된다(최소 1회). 같은 이벤트가 두 번 들어가지 않게 |
| 처리 못 한 이벤트 | 60초 넘게 ACK 안 된 것은 다른 writer 가 가져감 (`XAUTOCLAIM`) | writer 가 죽어도 이벤트가 멈춰 있지 않게 |
| 없는 링크의 클릭 | 그 클릭만 버리고 나머지를 저장 (`result="orphan"` 으로 셈) | 앱은 링크를 지우지 않지만 seed.sql · 백업 복원은 지운다. 클릭 하나가 묶음 전체를 막아 큐가 멈추지 않게 |
| Redis 장애 | `XADD` 실패 시 **지금처럼 DB 에 바로 INSERT** | 클릭을 버리지 않는다 |
| 유실 범위 | Redis AOF `appendfsync everysec`, 비동기 복제 → master 장애 시 **최대 약 1초치** | Write-behind 를 고르며 받아들인 대가 |
| 메모리 | `maxmemory-policy volatile-lru` | 캐시 키(TTL 있음)만 밀려나고 Stream(TTL 없음)은 지워지지 않는다. `allkeys-lru` 를 쓰면 쌓인 클릭이 지워질 수 있다 |
| 지연 | 통계에 최대 약 1초 늦게 반영 | |
| 감시 | Stream 길이 · 미처리 건수 지표, 경보 `SnipClickBacklog`(쌓이기만 하면 writer 장애) | |

- [x] 읽기 캐시 (cache-aside, 무효화, fail-open) 구현 · 테스트
- [x] Redis Sentinel StatefulSet, 앱의 Sentinel 접속
- [x] Write-behind: Stream 적재, click-writer, `event_id` 마이그레이션
- [ ] **서버 적용** 후 확인: Sentinel failover(master Pod 삭제), 캐시 적중률 (`snip_redirect_cache_total{result}`)

## 5. 인프라 확장 전후 성능 비교
모든 측정은 **sogang012 에서 k6**, 대상은 개발 환경(8888), `loadtest/README.md` 의 같은 데이터 · 시나리오 · 합격 기준을 쓴다. 한 단계씩 더하며 재서 **무엇이 얼마나 효과가 있었는지** 나눠 본다.

| 단계 | 구성 | 만드는 법 | 보는 것 |
| --- | --- | --- | --- |
| ① 기준선 | 지금 그대로 (API 1, DB 1) | **`scale-out.sh dev` 전에** 측정 (2026-12-05 완료) | mixed 한계 약 210 RPS, RTO API 9.4초 · DB 2.4초 ([결과](../loadtest/reports/2026-12-05-baseline/README.md)) |
| ② 로드 밸런서 + 수평 확장 | Gateway, API 4 (워커 4대) | `scale-out.sh dev` → `stage.sh lb` (2026-12-05 완료) | mixed 한계 약 771 RPS (3.7배), API Pod 장애 시 실패 1건 ([결과](../loadtest/reports/2026-12-05-lb/README.md)) |
| ③ + 읽기 캐시 | Redis Sentinel, cache-aside | `stage.sh cache` (2026-12-05 완료) | mixed 한계 약 829 RPS (+8%), 리다이렉트 중간값 5.2 → 3.7ms, Redis 장애 시 실패 0건. 한계는 API Pod CPU ([결과](../loadtest/reports/2026-12-05-cache/README.md)) |
| ④ + Write-behind | 클릭 묶음 저장 | `stage.sh full` (2026-12-06 완료) | mixed 한계 약 942 RPS (+14%), 같은 부하에서 API CPU −15% · DB CPU −25%, **DB 장애 중에도 리다이렉트 실패 0** ([결과](../loadtest/reports/2026-12-06-writebehind/README.md)) |
| ⑤ + DB 복제 | CloudNativePG, 통계 → replica | `migrate-db.sh dev` → `stage.sh full` (**나중에 구현**) | 통계 지연, **failover 시간(RTO) · 유실(RPO)** |

- `ops/k8s/app/stage.sh` 는 API 의 환경변수(`REDIS_SENTINELS`, `CLICK_WRITE_MODE`)로 기능을 켜고 끈다. `stage.sh seed` 는 측정 데이터를 다시 채우고 링크 캐시를 비운다.
- 각 단계에서 `load`(초당 120, 10분)와 `stress`(한계 처리량)를 잰다. 핵심 비교값인 `stress`(mixed)는 **3번 돌려 중간값**, 나머지는 1번씩 잰다.
- k6 결과와 함께 DB 연결 · 캐시 적중률 · Stream 미처리 건수를 기록해 병목이 어디로 옮겨 갔는지 남긴다 (Prometheus job `snip-api-dev` 등). Pod 별 CPU 는 metrics-server 가 없어 아직 서버별 `top` 으로 본다.

- [x] 단계 전환 스크립트, 개발 환경 지표 수집, 측정 절차 (`loadtest/README.md` 5장)

#### 완료 기준
- [ ] 단계별 평균 · p95 Latency (리다이렉트, 통계, 생성, 목록)
- [ ] 단계별 처리량(RPS)과 한계 처리량(stress 중단 지점)
- [ ] ① 대비 최종 개선율을 수치로 정리
- [ ] DB · Redis failover 시간과 데이터 유실 범위
