# 장애 실험 (#70)

실험 전용 환경(namespace `snip-chaos`)에 **일부러 장애를 만들어** 감지 → AI 분석 → Discord 보고 → 복구 흐름을 확인하고,
원인을 해결한 뒤 **같은 조건으로 다시 실행해** 개선 전후를 비교한다.
형식은 [장애 시나리오(#31)](../scenarios/README.md)를 따른다. HTTP · Prometheus · 에이전트 조회와 결과 정리는 `../scenarios/scenario.py` 를 그대로 쓴다.
스크립트는 팀 서버에서 실행하고, 끝나면(Ctrl-C 포함) **장애를 원상 복구하고 실험 데이터를 지운다.**

| 실험 | 장애 | 울리는 알림 | AI 에게 기대하는 판단 | 영향 (최대) |
| --- | --- | --- | --- | --- |
| c1 목록 API DB 병목 (#71) `c1-list-db.sh` | clicks 대량 + 목록 API 동시 요청 | `SnipChaosListLatencyHigh`, `SnipChaosDbPoolSaturated` | DB 병목 → **관찰**, 롤백 비권장 | snip-chaos 응답 지연, 공용 서버 CPU |
| c2 k8s 자가 복구 (#72) `c2-self-heal.sh` | api·db Pod 강제 삭제, 메모리 상한 초과 | `SnipChaosApiDown`, `SnipChaosPodRestarting`, `SnipChaosOOMKilled` | 자원 부족 → **상한 조정**, 롤백 비권장 | snip-chaos 일시 중단 |
| c3 권한 우회 (#73) `c3-user-spoof.sh` | `X-User-Id` 위조로 남의 링크 조회·삭제 | `SnipChaosDeleteSpike` | 비정상 접근 → **차단·조사**, 배포 문제 아님 | snip-chaos 실험 데이터만 |
| c4 DB 파괴와 백업 복구 (#74) `c4-db-restore.sh` | 테이블 삭제, namespace 삭제 | `SnipChaosHigh5xxRate`, `SnipChaosApiDown`, `SnipChaosClickRecordFailures` | 데이터 손실 → **백업 복구**, 롤백 비권장 | snip-chaos 데이터 전부 |
| c5 단축 코드 대입 (#75) `c5-code-scan.sh` | 무작위 코드 대량 요청 | `SnipChaosCodeScan`, `SnipChaosRedirectLatencyHigh` | 대입 공격 → **요청 제한**, 롤백 비권장 | snip-chaos 응답 지연 |

실험 스크립트(`c*.sh`)는 각 이슈에서 추가한다. 알림 규칙은 `ops/monitoring/prometheus/rules/snip-chaos.yml`.

## 안전장치

- **대상 확인**: `lib.sh` 의 `guard_target` 이 namespace 이름(`snip-chaos`)과 라벨(`snip.ops/purpose=chaos`)을 둘 다 확인하고, `API_URL` 이 운영 · 개발 포트(5001~5004)이면 시작하지 않는다.
- **운영 롤백 차단**: 실험 알림은 `namespace: snip-chaos` 라벨을 달고 나간다. ops-agent 는 이 라벨이 있는 알림에 롤백 버튼을 붙이지 않는다(#76). 규칙을 추가할 때는 집계식에 namespace 를 남기고(`sum by (namespace)`, 히스토그램은 `sum by (le, namespace)`, 비율은 `/ on(namespace)`), 규칙 `labels.namespace` 도 함께 적는다.
- **알림 분리**: 실험 알림 이름은 `SnipChaos*` 로 시작하고 `job="snip-chaos-api"` 만 본다. 운영 규칙(`job="snip-api"`)과 섞이지 않는다.
- **공용 서버**: 메모리는 컨테이너 상한(`limits.memory`)으로만 줄인다. 서버에 스왑이 없어 서버 전체 메모리를 고갈시키면 다른 팀 프로세스가 종료될 수 있다.
- **공개 안 함**: 실험 API 포트(5005)는 Funnel 로 공개하지 않는다. 웹은 호스트 포트 없이 클러스터 안에서만 연다(5006 은 다른 팀이 사용 중).

## 실행 전에

### 1) 실험 환경 만들기 (처음 한 번, 운영 전환 뒤 · 팀 확인 뒤)

```bash
cd ops/k8s/app
ss -ltn | grep -E ':5005 ' && echo "5005 를 이미 쓰는 중"   # 비어 있어야 한다
./make-secret.sh chaos                  # ~/snip-backend-dev/.env → snip-chaos/snip-env (DB 는 snip-chaos 안의 별도 인스턴스)
./make-pull-secret.sh snip-chaos
kubectl apply -k overlays/chaos
kubectl -n snip-chaos rollout status deploy/snip-api --timeout=300s
curl -s localhost:5005/healthz          # {"status":"ok",...}
```

모니터링에 실험 수집 대상(`snip-chaos-api`, #76)과 이 규칙 파일이 반영돼 있어야 한다.

```bash
docker exec snip-prometheus wget -qO- 'http://localhost:9090/api/v1/query?query=up%7Bjob%3D%22snip-chaos-api%22%7D'   # value 가 "1"
docker exec snip-prometheus wget -qO- http://localhost:9090/api/v1/rules | grep -c SnipChaos                           # 0 이 아니어야 한다
```

### 2) 팀 공지 (필수)

공용 서버의 CPU · 메모리를 쓴다. 실행 시간대를 팀과 정하고 미리 알린다. 공지 예시:

> **[장애 실험]** `12/xx(x) 14:00~14:40` 실험 환경(snip-chaos, 5005)에서 장애 실험을 합니다. 운영 · 개발에는 영향이 없습니다.
> - 14:00 c1 목록 API DB 병목 (MODE=before)
> - 14:20 c2 Pod 강제 삭제
> #monitoring 에 "운영이 아닌 환경" 보고가 올라옵니다. 롤백 버튼은 붙지 않습니다.

실험끼리는 **알림이 해결된 뒤**(보통 5분 안팎) 실행한다. 스크립트가 firing 중인 알림이 있으면 시작하지 않는다.

### 3) 서버에 복사

`ops/chaos` 는 `ops/scenarios/scenario.py` 를 쓰므로 두 폴더를 같은 곳에 둔다.

```bash
# 로컬(레포 루트)에서
rsync -av ops/scenarios ops/chaos <계정>@<팀서버>:~/snip-ops/
```

### 4) 준비 상태 확인 (서버)

| 확인 | 명령 |
| --- | --- |
| 실험 환경이 떠 있다 | `kubectl -n snip-chaos get pods` |
| 실험 API 가 응답한다 | `curl -s localhost:5005/healthz` |
| Prometheus 가 실험 API 를 수집한다 | 위 1) 의 `up{job="snip-chaos-api"}` |
| 모니터링 · 에이전트가 떠 있다 | `docker ps --format '{{.Names}}' \| grep -E 'snip-(prometheus\|alertmanager\|ops-agent)'` |

`kubectl` · `docker` · `python3`(3.10 이상)가 필요하다. 서버 python3 에 따로 설치할 패키지는 없다.

## 공통 흐름

1. 정상 트래픽을 `BASELINE_SECONDS`(기본 60초) 흘린다.
2. 장애를 만든다 (`FAULT` 사건 기록).
3. 알림 firing → AI 분석 → Discord 보고를 기다린다. 시간이 다 되면 다음 단계로 넘어간다.
4. 원상 복구하고 정상 응답을 확인한다 (`RECOVERED`).
5. 결과 파일을 만든다.

**개선 전후 비교**: `MODE=before` 로 실행 → 해결(코드 · 설정)을 적용 → 같은 조건으로 `MODE=after` 실행.

```bash
cd ~/snip-ops/chaos && MODE=before ./c1-list-db.sh
# ... 해결 적용 (예: kubectl -n snip-chaos set image deploy/snip-api snip-api=hjkim18/snip-backend:dev-N migrate=hjkim18/snip-backend:dev-N) ...
cd ~/snip-ops/chaos && MODE=after ./c1-list-db.sh
```

## c4 DB 파괴와 백업 복구 (#74)

```bash
cd ~/snip-ops/chaos && MODE=before ./c4-db-restore.sh          # a(테이블 삭제) · b(볼륨 삭제)
PHASES="a" MODE=before ./c4-db-restore.sh                       # 단계 하나만
```

- **실험 환경의 데이터를 모두 지운다. 다른 실험(c1 · c2 · c3 · c5)을 끝낸 뒤 마지막에 실행한다.** c1 의 대량 데이터도 지워지므로 c1 을 다시 돌릴 때는 `SEED=1`(기본)로 다시 채운다.
- a: `clicks` · `urls` · `users` · `alembic_version` 테이블 삭제. b: `snip-db` 를 내리고 PVC `data-snip-db-0` 삭제 → 빈 DB 로 다시 시작.
- 단계마다 실험 링크를 새로 만들고 트래픽(클릭 쓰기)을 흘린 상태에서 장애를 만든다. 데이터가 사라지면 실험 링크도 없으므로 복구는 `/healthz` 로 확인한다.
- 복구: before 는 백업이 없어 API 재시작(마이그레이션)으로 빈 테이블만 만든다. after 는 `c4-restore-job.yaml` 로 가장 최근 백업에서 복원한다.
- 결과 파일 끝 **c4 측정** 표: 단계별 복구 시간(RTO), 장애 직전 → 복구 뒤 행 수(users · urls · clicks), 마지막 백업 이후 시간(RPO), 복원한 백업 파일.
- 추가 변수: `PHASES`(`a b`), `PHASE_ALERT_TIMEOUT`(180), `PHASE_GAP_SECONDS`(60), `BACKUP_NOW`(after 에서 1 이면 장애 직전에 백업을 하나 더 만든다)

**해결 적용 (MODE=after 전, 팀 확인 후)**: 10분마다 `pg_dump` 백업. 백업은 DB 와 다른 PVC 에 두고, StorageClass `local-path-retain`(삭제 정책 Retain)이라 PVC 나 namespace 를 지워도 볼륨이 남는다.

```bash
kubectl get sc local-path -o jsonpath='{.provisioner}'; echo      # rancher.io/local-path 인지 확인
kubectl apply --dry-run=server -f ~/snip-ops/chaos/c4-backup.yaml  # 먼저 검사
kubectl apply -f ~/snip-ops/chaos/c4-backup.yaml
kubectl -n snip-chaos create job --from=cronjob/snip-db-backup snip-db-backup-first
kubectl -n snip-chaos logs job/snip-db-backup-first                # BACKUP /backup/snip-....dump
MODE=after ./c4-db-restore.sh
```

참고(클라우드 작업 공간 Postgres 16): 링크 1만 · 클릭 50만 DB 의 덤프는 약 27MB, `pg_restore --clean --if-exists --no-owner` 로 테이블 삭제 뒤 복원하면 행 수와 `alembic_version` 이 그대로 돌아왔다.

## 결과 기록

`~/snip-chaos-results/<실험>-<before|after>-<시각>.md` 가 만들어진다. 맨 위에 MODE · namespace · 이미지가 있고, 그 아래는 #31 과 같다.

- **타임라인** — 실험 사건(장애 시작 · 복구), Prometheus 알림 firing, 에이전트 로그(알림 수신 · 분석 완료 · 보고)를 시각순으로
- **소요 시간** — 장애 시작부터 알림 firing · 에이전트 수신 · 분석 완료 · Discord 보고 · 복구 확인까지
- **AI 보고 내용** — 에이전트가 남긴 분석 결과(원인, 근거, 권장 조치, 신뢰도)

알림 해결 보고 등은 스크립트가 끝난 뒤 올 수 있다. 몇 분 뒤 다시 만든다:

```bash
./timeline.sh ~/snip-chaos-results/c1-list-db-before-<시각>.events.tsv
```

Discord 보고 화면은 캡처해 같은 폴더에 둔다. Epic #70 에는 아래 표로 요약한다.

| 실험 | 실행 | 알림 firing | Discord 보고 | 복구 | AI 판단 (원인 / 권장 조치 / 신뢰도) | 기대와 일치 | 개선 전 → 후 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| c1 | before / after | +분:초 | +분:초 | +분:초 | | O / X | p95 |
| c2 | | | | | | | 복구 시간 |
| c3 | | | | | | | 공격 성공률 |
| c4 | | | | | | | RTO / RPO |
| c5 | | | | | | | 대입 성공 수, p95 |

## 설정 (환경변수)

| 변수 | 기본값 | 내용 |
| --- | --- | --- |
| `MODE` | `before` | `before`(해결 전) / `after`(해결 후). 결과 파일 이름에 들어간다 |
| `NAMESPACE` | `snip-chaos` | 다른 값이면 시작하지 않는다 |
| `API_URL` | `http://localhost:5005` | 실험 API. 5001~5004 면 시작하지 않는다 |
| `RESULTS_DIR` | `~/snip-chaos-results` | 결과 폴더 |
| `CHAOS_USER` | `ops-chaos` | 실험 사용자 이름의 앞부분. 이 이름으로 시작하는 사용자 데이터를 끝에 지운다 |
| `TRAFFIC_RPS` | `2` | 배경 트래픽. 알림 규칙은 분당 3건 이상일 때만 판단한다 |
| `BASELINE_SECONDS` | `60` | 장애 전 정상 트래픽 시간 |
| `ALERT_TIMEOUT` · `REPORT_TIMEOUT` | `600` · `300` | 알림 · 보고를 기다리는 최대 초 |
| `YES=1` | | 확인 질문을 건너뛴다 |
| `IGNORE_FIRING` | | 시작 전 점검에서 무시할 firing 알림 이름 (공백 구분) |

## 비정상 종료 뒤 정리

```bash
cd ~/snip-ops/chaos && ./cleanup.sh   # 실험 사용자 데이터 · k6 컨테이너 정리, 메모리 상한이 바뀐 채 남았으면 알려 줌
```

실험 환경을 통째로 지우려면 `kubectl delete ns snip-chaos` (PVC 삭제 정책이 Delete 라 데이터도 지워진다). 다시 만들 때는 위 1) 부터.
