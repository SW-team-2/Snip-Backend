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

- **대상 확인**: `lib.sh` 의 `guard_target` 이 namespace 이름(`snip-chaos`)과 라벨(`snip.ops/purpose=chaos`)을 둘 다 확인하고, `API_URL` 이 운영 · 개발 포트(8000 · 8080 · 8081 · 8888)이면 시작하지 않는다.
- **운영 롤백 차단**: 실험 알림은 `namespace: snip-chaos` 라벨을 달고 나간다. ops-agent 는 이 라벨이 있는 알림에 롤백 버튼을 붙이지 않는다(#76). 규칙을 추가할 때는 집계식에 namespace 를 남기고(`sum by (namespace)`, 히스토그램은 `sum by (le, namespace)`, 비율은 `/ on(namespace)`), 규칙 `labels.namespace` 도 함께 적는다.
- **알림 분리**: 실험 알림 이름은 `SnipChaos*` 로 시작하고 `job="snip-chaos-api"` 만 본다. 운영 규칙(`job="snip-api"`)과 섞이지 않는다.
- **공용 서버**: 메모리는 컨테이너 상한(`limits.memory`)으로만 줄인다. 서버에 스왑이 없어 서버 전체 메모리를 고갈시키면 다른 팀 프로세스가 종료될 수 있다.
- **공개 안 함**: 실험 API 포트(5005)는 Funnel 로 공개하지 않는다. 웹은 호스트 포트 없이 클러스터 안에서만 연다(5006 은 다른 팀이 사용 중).

## 실행 전에

### 1) 실험 환경 만들기 (처음 한 번, 운영 전환 뒤 · 팀 확인 뒤)

API 입구는 Gateway(nginx)다. 처음이면 `bash ops/k8s/gateway/install.sh` 를 먼저 실행한다(클러스터에 한 번).
실험 환경은 dev · prod 와 달리 **단일 DB · 캐시 없음 · 클릭 바로 저장**으로 둔다. 실험을 설계한 조건 그대로다 (`overlays/chaos/kustomization.yaml`).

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

실험은 한 번에 하나만 돈다 (#134, 잠금 파일 `~/.snip-chaos.lock`). 다른 실험 · `cleanup.sh` · `set-image.sh` 가 돌고 있으면 바로 멈추고 누가 언제부터 잡았는지 보여 준다.
공지는 그대로 한다 (잠금은 같은 서버 계정끼리만 막는다).

### 3) 서버에 복사

`ops/chaos` 는 `ops/scenarios/scenario.py` 를, c1 은 `loadtest/seed.sql` 을 쓰므로 세 폴더를 같은 곳에 둔다.

```bash
# 로컬(레포 루트)에서
rsync -av ops/scenarios ops/chaos loadtest <계정>@<팀서버>:~/snip-ops/   # loadtest: c1 의 대량 데이터(seed.sql)
```

서버의 저장소 클론에서 꺼낼 수도 있다. 공용 작업 폴더라면 pull 하지 말고 fetch 한 main 에서 꺼낸다.

```bash
git fetch -q origin
mkdir -p ~/snip-ops && git archive origin/main ops/chaos ops/scenarios loadtest | tar -x -C ~/snip-ops --transform 's,^ops/,,'
rmdir ~/snip-ops/ops 2>/dev/null   # 빈 폴더가 남는다
```

### 4) 준비 상태 확인 (서버)

| 확인 | 명령 |
| --- | --- |
| 실험 환경이 떠 있다 | `kubectl -n snip-chaos get pods` |
| 실험 환경 라벨이 있다 | `kubectl get ns snip-chaos --show-labels` 에 `snip.ops/purpose=chaos` (없으면 시작하지 않는다. 라벨 없이 만든 namespace 는 `kubectl label namespace snip-chaos snip.ops/purpose=chaos`) |
| 실험 API 가 응답한다 | `curl -s localhost:5005/healthz` |
| Prometheus 가 실험 API 를 수집한다 | 위 1) 의 `up{job="snip-chaos-api"}` |
| 모니터링 · 에이전트가 떠 있다 | `docker ps --format '{{.Names}}' \| grep -E 'snip-(prometheus\|alertmanager\|ops-agent)'` |

`kubectl` · `docker` · `python3`(3.10 이상)가 필요하다. 서버 python3 에 따로 설치할 패키지는 없다.

실험은 10~20분 걸린다. SSH 가 끊겨도 멈추지 않게 백그라운드로 돌리고 로그를 따라 본다. 이때는 확인 질문에 답할 수 없으니 `YES=1` 을 붙인다(팀 공지를 한 뒤).

```bash
cd ~/snip-ops/chaos && nohup env MODE=before YES=1 ./c2-self-heal.sh > ~/snip-chaos-results/c2-before.log 2>&1 &
tail -f ~/snip-chaos-results/c2-before.log   # Ctrl-C 로 빠져나와도 실험은 계속된다
```

## 공통 흐름

1. 정상 트래픽을 `BASELINE_SECONDS`(기본 60초) 흘린다.
2. 장애를 만든다 (`FAULT` 사건 기록).
3. 알림 firing → AI 분석 → Discord 보고를 기다린다. 시간이 다 되면 다음 단계로 넘어간다.
4. 원상 복구하고 정상 응답을 확인한다 (`RECOVERED`).
5. 결과 파일을 만든다.

**개선 전후 비교**: `MODE=before` 로 실행 → 해결(코드 · 설정)을 적용 → 같은 조건으로 `MODE=after` 실행.

**코드로 해결하는 실험(c1 · c3 · c5)은 before 와 after 의 이미지가 해결 코드만 달라야 한다.** before 는 해결이 머지되기 직전의 main 이미지(`dev-N`), after 는 해결이 들어간 main 이미지(`dev-M`)로 실험 환경을 맞춘다. 운영 이미지(`prod-*`)로 before 를 돌리면 그 사이 다른 변경까지 차이에 섞인다. 이미지 번호는 Jenkins `snip-backend-dev` 빌드 번호다.

```bash
cd ~/snip-ops/chaos && ./set-image.sh dev-N && curl -s localhost:5005/healthz   # version 확인
```

**이미지는 `set-image.sh` 로 바꾼다** (#125). `snip-api` · `migrate` 이미지를 바꾸고 rollout 을 기다린 뒤, 실험용 배포 이력 `~/snip-backend/chaos-deploy-history.jsonl`(`CHAOS_HISTORY`)에 한 줄 남긴다. AI 분석(ops-mcp `get_deployment_history`)이 실험 경보 때 이 이력을 읽어 "직전 배포" 를 근거로 쓴다. `kubectl set image` · `kubectl rollout undo` 를 직접 쓰면 이력이 남지 않는다. 사람이 되돌릴 때도 `./set-image.sh dev-<이전> --reason rollback`.
- 이력 파일은 모니터링 compose 가 ops-mcp 에 읽기 전용으로 마운트한다. 처음 한 번 `touch ~/snip-backend/chaos-deploy-history.jsonl`.
- rollout 이 실패해도 `result: failed` 로 기록하고 종료 코드 1.

```bash
cd ~/snip-ops/chaos && MODE=before ./c1-list-db.sh
# ... 해결 적용 (예: ./set-image.sh dev-M) ...
cd ~/snip-ops/chaos && MODE=after ./c1-list-db.sh
```

## c1 목록 API DB 병목 (#71)

```bash
cd ~/snip-ops/chaos && LOAD_MINUTES=2 MODE=before ./c1-list-db.sh     # 먼저 짧게: p95 를 보고 LIST_RPS 를 정한다
LIST_RPS=20 MODE=before ./c1-list-db.sh                                  # 본 실험 (기본 8분)
```

- 시작할 때 실험 DB 에 `loadtest/seed.sql` 로 대량 데이터(사용자 `loadtest`, 링크 1만 · 클릭 50만)를 다시 채운다. 서버에 복사할 때 `loadtest` 도 함께 복사한다. 이 데이터는 after 실행에도 쓰므로 끝나도 지우지 않는다.
- 부하는 k6(`grafana/k6:2.3.0`, 컨테이너 `snip-chaos-k6-<실행 ID>`)로 프론트와 같은 요청 `GET /api/links?page=1&pageSize=100&sort=createdAtDesc` 를 보낸다. 요청하는 사용자는 기본이 링크 1개인 실험 사용자(`LIST_AS=chaos`), `LIST_AS=loadtest` 면 링크 1만 개 사용자.
- 전후 비교가 공정하도록 부하는 알림과 상관없이 항상 `LOAD_MINUTES` 분을 채운다. 결과 파일 끝에 **c1 측정** 표(p50 · p95 · p99 · 실패율 · 처리 못 한 요청)가 붙는다.
- **공용 서버 CPU 주의**: 개선 전 코드는 요청마다 클릭 50만 건을 읽는다. 짧게 돌려 보고 p95 가 500ms 를 넘는 가장 낮은 `LIST_RPS` 를 고른 뒤, after 도 같은 값으로 실행한다.
- 추가 변수: `LIST_RPS`(20), `LOAD_MINUTES`(8), `LIST_AS`(chaos), `SEED`(1), `SEED_LINKS` · `SEED_CLICKS` · `SEED_SKEW`(10000 · 500000 · 3), `SEED_SQL`(경로 직접 지정), `K6_IMAGE`

**원인**: 목록 API(`app/services/links.py`)가 클릭 수를 셀 때 `clicks` 전체를 `url_id` 로 묶은 뒤 내 링크와 조인했다. 링크가 몇 개 없는 사용자도 요청마다 모든 클릭을 읽었다.

**해결 (#71)**: 생성일 정렬은 페이지의 링크(최대 100개)를 먼저 고르고 그 링크들의 클릭만 센다(`clicks(url_id, clicked_at)` 인덱스 사용). 클릭 수 정렬은 내 링크의 클릭만 센다. 응답 내용은 같다(`tests/test_links_list.py`, 질의 범위를 확인하는 테스트 포함).

**해결 적용 (MODE=after 전)**: 해결이 들어간 main 이 dev 로 배포되면(`snip-backend-dev` 빌드 번호 N) 실험 환경 이미지를 바꾼다.

```bash
./set-image.sh dev-N
LIST_RPS=<before 와 같은 값> MODE=after ./c1-list-db.sh
```

참고 측정 (클라우드 작업 공간 2코어, Postgres 16, 링크 1만 · 클릭 50만, 앱 1개, k6 초당 40건 30초, 링크 5개 사용자):

| | p50 | p95 | p99 | 처리 못 한 요청 |
| --- | --- | --- | --- | --- |
| 개선 전 | 9,417ms | 17,160ms | 17,977ms | 298 / 1,200 |
| 개선 후 | 5ms | 7ms | 8ms | 0 / 1,200 |

함수 단위(요청 30번 중앙값, pageSize 100): 링크 5개 사용자 생성일 정렬 50.3 → 1.7ms, 클릭 수 정렬 52.1 → 1.5ms. 링크 1만 개 사용자 생성일 정렬 55.4 → 10.5ms. **링크 1만 개 사용자의 클릭 수 정렬은 54.8 → 82.6ms 로 느려진다**(이 사용자가 클릭 50만 건을 모두 가져 범위를 좁혀도 읽는 양이 같고 확인 비용만 늘어남). 프론트는 클릭 수 정렬을 쓰지 않는다.

## c2 k8s 자가 복구 (#72)

```bash
cd ~/snip-ops/chaos && MODE=before ./c2-self-heal.sh          # a · b · c 모두 (약 15~20분)
PHASES="a" MODE=before ./c2-self-heal.sh                        # 단계 하나만
```

| 단계 | 장애 | 재는 것 | 울리는 알림 |
| --- | --- | --- | --- |
| a | API Pod 하나 강제 삭제 | 응답이 끊긴 시간, 실패 비율 | `SnipChaosApiDown` (30초 안에 복구되면 안 울림) |
| b | DB Pod(`snip-db-0`) 강제 삭제 | DB 복구 뒤 API 가 재시작 없이 연결을 다시 잡는지 | `SnipChaosHigh5xxRate` |
| c | API 메모리 상한을 `MEM_LIMIT`(기본 128Mi)로 낮추고 부하 | 평소 · 최대 메모리, 재시작 횟수, 반복 재시작(CrashLoopBackOff) | `SnipChaosOOMKilled`, `SnipChaosPodRestarting` (kube-state-metrics 수집 필요, #85) |

- 측정은 스크립트가 직접 한다. 0.5초마다 실험 링크를 요청해 302 가 아니면 실패로 센다. 결과 파일 끝에 **c2 측정** 표가 붙는다.
- Pod 강제 삭제는 새 Pod 를 만드는 것이라 재시작 횟수가 오르지 않는다. a · b 에서 `SnipChaosPodRestarting` 이 안 울리는 게 정상이다.
- c 는 끝나면 메모리 상한을 원래 값으로 되돌린다. `cleanup.sh` 로도 확인할 수 있다.
- 추가 변수: `PHASES`(기본 `a b c`), `MEM_LIMIT`, `LOAD_SECONDS`(120), `LOAD_CONCURRENCY`(20), `PHASE_ALERT_TIMEOUT`(180), `PHASE_GAP_SECONDS`(60)

**해결 적용 (MODE=after 전)** — API 를 2개로 늘려 하나가 죽어도 다른 하나가 응답하게 한다.

```bash
kubectl -n snip-chaos scale deploy/snip-api --replicas=2
kubectl -n snip-chaos apply -f ~/snip-ops/chaos/c2-after-pdb.yaml
MODE=after ./c2-self-heal.sh
# 끝나면 되돌리기
kubectl -n snip-chaos delete -f ~/snip-ops/chaos/c2-after-pdb.yaml
kubectl -n snip-chaos scale deploy/snip-api --replicas=1
```

- 이미 켜져 있는 것: DB 연결 재확인(`pool_pre_ping=True`, `app/core/db.py`), readiness(`/healthz`) · liveness(포트) probe. b 의 결과가 좋다면 이 설정 덕분이다.
- 메모리 상한은 c 의 "평소 · 최대 메모리" 를 보고 정한다 (지금 512Mi).
- **운영(base)에 replicas 2 를 넣기 전에 확인할 것**: Prometheus 가 NodePort(8000) 하나로 수집해서 Pod 가 둘이면 요청마다 다른 Pod 의 카운터를 읽는다. rate 계산(오류율 · 지연 경보)이 흔들릴 수 있으므로 Pod 별 수집 방법을 먼저 정한다.

## c3 권한 우회 (#73)

```bash
cd ~/snip-ops/chaos && MODE=before ./c3-user-spoof.sh
```

- 공격자 1명과 피해자 `VICTIMS`(5)명 · 각 링크 `LINKS_PER_VICTIM`(10)개를 이 순서로 만든다. 공격자는 피해자 id 를 모른 채 `X-User-Id` 를 **자기 id 앞뒤 `SCAN_SPAN`(20)개**로 바꿔 가며 목록을 조회하고, 피해자 링크를 `ATTACK_DELAY`(1초) 간격으로 지운다. id 가 순번이면 바로 옆 번호가 다른 사용자다.
- 피해자가 아닌 사용자(c1 의 `loadtest` 등)는 **조회만** 하고 지우지 않는다. 그래도 몇 명의 목록을 볼 수 있었는지는 기록한다.
- 경보 `SnipChaosDeleteSpike` 는 2분 평균 분당 10건 초과가 1분 이어질 때 울린다. 기본값(50개, 1초 간격)이면 분당 약 25건.
- 끝나면 지워진 피해자 링크를 DB 에서 되돌리고(삭제는 `deleted_at` 만 채우는 방식이라 복원 가능), 실험 사용자 데이터를 지운다.
- 결과 파일 끝 **c3 측정** 표: 공격 성공률(지운 링크 / 피해자 링크), 조회된 사용자 수, 탐지까지 걸린 시간, 복원한 링크 수, 응답 코드 분포.
- 공격 · 확인은 `c3_spoof.py`(표준 라이브러리만)가 한다. `POST /api/users` 응답에 `token` 이 있으면(해결 후) 정상 사용자 요청은 `Authorization: Bearer` 로 보내고, 공격은 여전히 `X-User-Id` 만 위조한다.

**해결 (#73)**: 새 사용자 id 를 순번이 아니라 무작위(1억 ~ 21억)로 만든다(`app/services/users.py`). API 모양(id 는 정수)이 그대로라 프론트 변경이 없다. 해결 이미지로 바꾼 뒤 `MODE=after` 로 실행하면 이웃 번호가 비어 있어 위조한 `X-User-Id` 요청이 모두 401 이어야 한다(공격 성공률 0%).

참고 (클라우드 작업 공간 Postgres 16, 피해자 5명 × 링크 10개, 공격자 id 앞뒤 20개): 개선 전 공격자 id 7 · 피해자 8~12 → 조회된 사용자 11명, 피해자 링크 50/50 삭제. 개선 후 공격자 id 15억대 · 피해자 3.8억~20.8억 → 40번 모두 401, 삭제 0/50.

**남은 위험**: 이미 있는 순번 id 사용자(운영 몇 명)는 그대로 노출된다. 또 `POST /api/users` 는 이미 있는 닉네임이면 그 사용자를 돌려주므로(재방문), 남의 닉네임을 알면 그 사람의 id 를 받을 수 있다. 서명 토큰도 이 문제는 막지 못한다. 완전히 막으려면 비밀번호 같은 로그인 수단이 필요하다(범위 밖, 팀 논의).

## c4 DB 파괴와 백업 복구 (#74)

```bash
cd ~/snip-ops/chaos && MODE=before ./c4-db-restore.sh          # a(테이블 삭제) · b(볼륨 삭제)
PHASES="a" MODE=before ./c4-db-restore.sh                       # 단계 하나만
```

- **실험 환경의 데이터를 모두 지운다. 다른 실험(c1 · c2 · c3 · c5)을 끝낸 뒤 마지막에 실행한다.** c1 의 대량 데이터도 지워지므로 c1 을 다시 돌릴 때는 `SEED=1`(기본)로 다시 채운다.
- a: `clicks` · `urls` · `users` · `alembic_version` 테이블 삭제. b: `snip-db` 를 내리고 PVC `data-snip-db-0` 삭제 → 빈 DB 로 다시 시작.
- 단계마다 실험 링크를 새로 만들고 트래픽(클릭 쓰기)을 흘린 상태에서 장애를 만든다. 데이터가 사라지면 실험 링크도 없으므로 복구는 `/healthz` 로 확인한다.
- 복구: before 는 백업이 없어 API 재시작(마이그레이션)으로 빈 테이블만 만든다. after 는 `c4-restore-job.yaml` 로 복원한다. 파일은 `RESTORE_FILE`(파일 이름)로 지정하고, 비우면 최근 백업부터 alembic_version 테이블이 들어 있는 첫 파일을 고른다. 측정 표의 RPO · 복원한 백업은 복원 Job 이 실제로 고른 파일 기준이다.
- 백업 검사(`c4-backup.yaml`): 테이블이 없으면 백업하지 않고, 직전 백업보다 urls 가 절반 아래로 줄면 `.suspect` 로 따로 둔다(둘 다 Job 실패). 장애 중 백업이 정상 백업을 밀어내지 않게 하기 위해서다. 의도한 대량 삭제 뒤에는 `kubectl -n snip-chaos set env cronjob/snip-db-backup ALLOW_DROP=1` 로 한 번 허용하고 `ALLOW_DROP-` 로 되돌린다(켜 둔 동안 백업 로그에 `WARN ALLOW_DROP=1`). 실험 데이터 정리(`cleanup_data`)로 urls 가 절반 아래로 줄 때도 같다.
- 결과 파일 끝 **c4 측정** 표: 단계별 복구 시간(RTO), 장애 직전 → 복구 뒤 행 수(users · urls · clicks), 마지막 백업 이후 시간(RPO), 복원한 백업 파일.
- 추가 변수: `PHASES`(`a b`), `PHASE_ALERT_TIMEOUT`(180), `PHASE_GAP_SECONDS`(60), `PHASE_ALERT_CLEAR`(300, 다음 단계 전에 이전 단계 경보가 풀리기를 기다리는 최대 초), `BACKUP_NOW`(after 에서 1 이면 장애 직전에 백업을 하나 더 만든다)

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

## c5 단축 코드 대입 (#75)

```bash
cd ~/snip-ops/chaos && MODE=before ./c5-code-scan.sh
```

- 실험 링크 `SEED_LINKS`(100)개를 `c5` + 소문자 · 숫자 2자(1,296개 공간) 코드로 만들고, k6(`grafana/k6:2.3.0`, 컨테이너 `snip-chaos-k6-<실행 ID>`)가 같은 공간을 `SCAN_SEED` 로 섞은 순서로 초당 `SCAN_RATE`(30)건, `SCAN_DURATION`(300)초 동안 대입한다. 전후 비교가 공정하도록 대입은 알림과 상관없이 끝까지 돈다.
- 공격자와 정상 사용자는 같은 서버에서 들어가 API 에 같은 IP 로 보인다. 프록시 뒤 서로 다른 사용자를 재현하려고 k6 가 `X-Forwarded-For` 를 다르게 보낸다(공격자 `ATTACKER_IP`, 정상 사용자 `USER_IP` 가 초당 `USER_RPS`(1)건 실험 링크 요청).
- 시작할 때 요청 제한이 MODE 와 맞는지 확인한다. before 에서 429 가 나오거나, after 에서 429 가 없거나 다른 `X-Forwarded-For` 까지 막히면 시작하지 않는다.
- 결과 파일 끝 **c5 결과** 표: 대입으로 찾아낸 링크 수, 대입 요청 상태별 수(302 · 404 · 429), 정상 사용자 리다이렉트 p95 · p99와 429 수, `snip_rate_limited_total` 증가량, 429 응답 형식(after).
- **after 에서는 `SnipChaosCodeScan` 이 울리지 않는 것이 정상이다.** 공격 IP 가 404 20번 만에 막혀 404 가 늘지 않는다. `ALERT_TIMEOUT`(기본 `SCAN_DURATION`)이 지나면 넘어간다.
- 추가 변수: `SCAN_RATE`(30), `SCAN_DURATION`(300), `SEED_LINKS`(100), `SCAN_SEED`(75), `USER_RPS`(1), `ATTACKER_IP` · `USER_IP`, `K6_IMAGE`

**원인**: 단축 코드 공간이 작고 요청 수 제한이 없어, 한 IP 가 코드를 차례로 넣어 남의 링크(원본 URL)를 찾아낼 수 있었다.

**해결 (#75)**: IP 별 요청 제한(`app/core/rate_limit.py`, v0.4.5). `GET /{code}` 초당 10건(순간 20), `/api/*` 초당 20건(순간 40), 1분 안에 404 를 20번 받은 IP 는 10분 동안 `GET /{code}` 차단. 초과하면 429 · `Retry-After`. 서버 설정 `RATE_LIMIT_ENABLED` 로 켜며 **기본은 꺼져 있다** (프록시 뒤에서 방문자 IP 를 구분하지 못하면 모든 방문자가 함께 막힌다). IP 는 uvicorn `FORWARDED_ALLOW_IPS` 가 믿는 프록시의 `X-Forwarded-For` 를 따른다.

**해결 적용 (MODE=after 전)**: before 는 해결 머지 직전 main 이미지(`dev-N`), after 는 해결이 들어간 main 이미지(`dev-M`)에 설정을 켠다.

```bash
./set-image.sh dev-M
kubectl -n snip-chaos set env deploy/snip-api RATE_LIMIT_ENABLED=true FORWARDED_ALLOW_IPS=10.244.0.0/16
kubectl -n snip-chaos rollout status deploy/snip-api
MODE=after ./c5-code-scan.sh       # SCAN_* 는 before 와 같은 값
# 끝나면 되돌리기
kubectl -n snip-chaos set env deploy/snip-api RATE_LIMIT_ENABLED- FORWARDED_ALLOW_IPS-
```

- 시작 점검이 "다른 X-Forwarded-For 도 429" 로 멈추면 NodePort 접속 주소가 `10.244.0.0/16` 밖이다. 실험 API(5005)는 공개하지 않으므로 `FORWARDED_ALLOW_IPS='*'` 로 둔다.
- **운영에 켜기 전에 확인할 것**: Funnel(tailscale)이 `X-Forwarded-For` 를 붙이는지, Pod 가 어느 주소에서 접속을 받는지. 헤더가 없으면 운영은 꺼 둔다.

참고 (로컬 SQLite API + k6, 기본값): 개선 전 링크 100/100 찾아냄. 개선 후 1/100, 대입 요청 302 1 · 404 20 · 429 580, 정상 사용자 302 20/20 (429 없음).

## 결과 기록

`~/snip-chaos-results/<실험>-<before|after>-<시각>.md` 가 만들어진다. 맨 위에 MODE · namespace · 이미지가 있고, 그 아래는 #31 과 같다.

- **타임라인** — 실험 사건(장애 시작 · 복구), Prometheus 알림 firing, 에이전트 로그(알림 수신 · 분석 완료 · 보고)를 시각순으로
- **소요 시간** — 장애 시작부터 알림 firing · 에이전트 수신 · 분석 완료 · Discord 보고 · 복구 확인까지
- **AI 보고 내용** — 에이전트가 남긴 분석 결과(원인, 근거, 권장 조치, 신뢰도)
- **실험별 측정표** (c1 · c3 · c4) — `<결과>.measure.md` 에 따로 쓰고 결과 끝에 붙인다

경보는 장애를 낸 시각 뒤에 시작된(activeAt) 것만 그 장애의 탐지로 센다. 이전 단계에서 울려 아직 firing 인 경보는 건너뛴다.

알림 해결 보고 등은 스크립트가 끝난 뒤 올 수 있다. 몇 분 뒤 다시 만든다(측정표는 `.measure.md` 에서 다시 붙는다):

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
| `API_URL` | `http://localhost:5005` | 실험 API. 운영 · 개발 포트(8000 · 8080 · 8081 · 8888)면 시작하지 않는다 |
| `RESULTS_DIR` | `~/snip-chaos-results` | 결과 폴더 |
| `CHAOS_USER` | `ops-chaos` | 실험 사용자 이름의 앞부분. 실행마다 `ops-chaos-<실행 ID>`(예: `c3b07141043`)로 쓰고, 끝에는 **그 실행분만** 지운다. 실행 ID 는 결과 맨 위에 나온다. 실행 ID 포함 21자 이하 |
| `CHAOS_LOCK` | `~/.snip-chaos.lock` | 실험 잠금 파일 (#134) |
| `TRAFFIC_RPS` | `2` | 배경 트래픽. 알림 규칙은 분당 3건 이상일 때만 판단한다 |
| `BASELINE_SECONDS` | `60` | 장애 전 정상 트래픽 시간 |
| `ALERT_TIMEOUT` · `REPORT_TIMEOUT` | `600` · `300` | 알림 · 보고를 기다리는 최대 초 |
| `YES=1` | | 확인 질문을 건너뛴다. 백그라운드(`nohup ... &`)로 돌릴 때는 꼭 붙인다 |
| `IGNORE_FIRING` | | 시작 전 점검에서 무시할 firing 알림 이름 (공백 구분) |
| `CHAOS_HISTORY` | `~/snip-backend/chaos-deploy-history.jsonl` | `set-image.sh` 가 쓰는 실험용 배포 이력 (ops-mcp 가 읽음) |
| `ROLLOUT_TIMEOUT` | `420s` | `set-image.sh` 의 rollout 대기 |

## 비정상 종료 뒤 정리

```bash
cd ~/snip-ops/chaos && ./cleanup.sh   # 실험 사용자 데이터 · k6 컨테이너 정리, 메모리 상한이 바뀐 채 남았으면 알려 줌
```

- `cleanup.sh` 는 **모든 실행분**(`ops-chaos*` 사용자, `snip-chaos-k6*` 컨테이너)을 지우므로, 실험이 돌고 있으면 멈춘다.
- "다른 실험이 실행 중" 이 나오는데 그 실험이 이미 끝났다면, 남은 백그라운드 프로세스(트래픽 · 공격)가 잠금을 쥐고 있는 것이다.
  그 프로세스는 아직 실험 환경에 요청을 보내고 있다. `fuser -v ~/.snip-chaos.lock` 으로 찾아 `kill` 한 뒤 `./cleanup.sh`.

실험 환경을 통째로 지우려면 `kubectl delete ns snip-chaos` (PVC 삭제 정책이 Delete 라 데이터도 지워진다). 다시 만들 때는 위 1) 부터.
