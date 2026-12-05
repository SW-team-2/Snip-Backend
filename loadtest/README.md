# 부하테스트 (k6)

아키텍처 확장(로드밸런서 · 캐시 · DB 복제) **전후의 효과를 같은 조건에서 비교**하기 위한 부하테스트입니다.

> **현재 상태**: 백엔드 1개 + PostgreSQL 1개 구조입니다. 로드밸런서, 캐시, DB 복제는 **아직 구현되지 않았습니다.**
> 이 문서의 1~4장은 **지금 바로** 쓸 수 있고, 5장은 각 기술을 **도입한 뒤에** 추가로 측정할 항목입니다.

| 파일 | 역할 |
| --- | --- |
| `seed.sql` | 테스트 데이터를 매번 같은 상태로 다시 채움 (`loadtest` 사용자의 링크·클릭만 다시 만듦) |
| `snip.js` | k6 시나리오. 요청 묶음(`MIX`)을 정해진 강도(`TEST_TYPE`)로 실행 |
| `run.sh` | Jenkins 서버에서 k6 를 Docker 이미지로 실행하고 결과를 `results/` 에 저장 |
| `failover.py` | 장애 복구 측정: Pod 를 강제 삭제하고 RTO(복구 시간) · RPO(데이터 유실)를 잼 (7장) |
| `test_failover.py` | `failover.py` 의 RTO · RPO 계산 테스트. CI 에서는 돌지 않으므로 스크립트를 고치면 `python -m pytest loadtest/` 로 직접 실행 |

---

## 1. 시나리오

### 요청 묶음 (`MIX`)

| 요청 | `mixed` (기본) | `read` | `write` |
| --- | --- | --- | --- |
| `GET /{code}` 리다이렉트 | 90% | 94% | |
| `GET /api/links/{id}/analytics` 통계 | 5% | 5% | |
| `POST /api/links` 링크 생성 | 4% | | 100% |
| `GET /api/links` 목록 | 1% | 1% | |

- `mixed`: 실제 사용 패턴. **아키텍처 비교의 기준**입니다.
- `read` / `write`: 읽기와 쓰기 성능을 따로 봅니다. 캐시와 DB 복제는 읽기에 효과가 나고 쓰기는 줄여 주지 않으므로, 나중에 효과를 나눠서 설명할 때 씁니다.
- 리다이렉트는 **조회와 함께 클릭 1건을 저장**합니다. 그래서 `read` 에서도 `clicks` 테이블 쓰기는 발생합니다.
- 리다이렉트 대상 코드는 **인기 링크에 몰리는 분포**로 고릅니다 (`SKEW`, 기본 3에서 상위 1% 링크가 클릭의 약 20%).
- 302 응답을 **따라가지 않습니다.** 따라가면 원본 사이트(외부)까지 요청을 보냅니다.

### 강도 (`TEST_TYPE`)

| 종류 | 부하 | 목적 |
| --- | --- | --- |
| `smoke` | 초당 2요청, 1분 | 스크립트·환경이 정상인지 확인 |
| `load` | 초당 `RATE`(기본 50), 10분 | 평소 트래픽에서의 응답 시간 |
| `stress` | 초당 10 → `MAX_RATE`(기본 1000), 10분간 증가 | **한계 처리량**. 기준을 넘는 순간 중단 |
| `soak` | 초당 `RATE`, `SOAK_DURATION`(기본 30분) | 오래 돌렸을 때 응답 시간이 늘어나는지, 메모리·DB 연결이 새는지 |

모두 **초당 요청 수를 고정**하는 방식이라, 서버가 느려져도 같은 부하가 들어가 전후 비교가 공정합니다.

### 합격 기준

| 항목 | 기준 |
| --- | --- |
| 에러율 | 1% 미만 |
| p95 | 리다이렉트 300ms, 통계 1000ms, 생성·목록 500ms 미만 |

`stress` 는 에러율과 그 묶음의 **대표 요청**(`mixed`·`read` 는 리다이렉트, `write` 는 링크 생성)의 p95 가 기준을 넘는 순간 멈춥니다.

---

## 2. 실행 절차

**대상은 개발 환경(8888)입니다.** 운영(8000)에서 돌리면 테스트 데이터가 운영 DB 에 쌓입니다.

### 데이터 준비 (측정할 때마다 매번)

kubectl 이 되는 팀 서버(sogang004)의 이 레포 폴더에서 실행합니다. `ops/k8s/app/stage.sh` 가 지금 DB(단일 PostgreSQL 이든 복제 primary 든)에 넣고, 링크 캐시도 비웁니다.

```bash
cd ~/Snip-Backend
./ops/k8s/app/stage.sh seed 10000 500000 3 < loadtest/seed.sql
```

- 숫자는 순서대로 링크 수, 클릭 수, 쏠림(`skew`)입니다. 링크 수 · 쏠림은 k6 의 `LINKS`, `SKEW` 와 **같은 값**이어야 합니다.
- 기본값(링크 1만, 클릭 50만)은 로컬에서 약 5초 걸립니다.
- 캐시를 비우는 이유: `seed.sql` 은 테스트 링크를 지우고 새 번호로 다시 만듭니다. 캐시에 옛 번호가 남으면 그동안의 클릭이 저장되지 않습니다.

### 부하테스트

```bash
export BASE_URL=http://<팀서버IP>:8888

./loadtest/run.sh smoke baseline                 # 먼저 정상 동작 확인
RATE=120 ./loadtest/run.sh load baseline         # 평소 트래픽 (mixed, 초당 120. 기본값 50 이 아니라 120 으로 비교)
./loadtest/run.sh stress baseline                # 한계 처리량 (mixed)
MIX=read  ./loadtest/run.sh stress baseline      # 읽기만의 한계
MIX=write ./loadtest/run.sh stress baseline      # 쓰기만의 한계
./loadtest/run.sh soak baseline                  # 30분 유지
```

결과는 `loadtest/results/<날짜시각>-<라벨>-<종류>-<묶음>.json` 으로 저장됩니다. 라벨은 단계마다 `baseline`, `lb`, `cache`, `writebehind`, `replica` 로 바꿔 주세요 (5장).

### 그래프로 보기 (k6 웹 대시보드)

요약(JSON)의 p95 는 **테스트 시작부터의 누적값**이라, 응답 시간이 언제부터 늘었는지는 알 수 없습니다. 시간에 따른 RPS · 응답 시간 · 에러 그래프는 대시보드로 봅니다.

- **끝난 뒤 보기**: 같은 이름의 `.html` 파일이 `results/` 에 함께 저장됩니다. 내 PC 로 가져와 브라우저로 엽니다 (인터넷 연결 불필요).
  ```bash
  scp <계정>@<Jenkins서버>:~/snip-loadtest/loadtest/results/*.html ~/Downloads/
  ```
- **실시간으로 보기**: 대시보드는 Jenkins 서버 안(`127.0.0.1:5665`)에서만 열립니다. 내 PC 에서 SSH 터널을 연 뒤 브라우저에서 `http://localhost:5665` 에 접속합니다.
  ```bash
  ssh -L 5665:localhost:5665 <계정>@<Jenkins서버>
  ```
- 대시보드는 **테스트가 실행되는 동안만** 열려 있습니다. 끝난 뒤에는 `.html` 파일로 봅니다.
- 테스트가 너무 짧으면(수십 초 이하) 데이터가 부족해 `.html` 이 만들어지지 않습니다. 1분인 `smoke` 이상은 정상적으로 생성됩니다.

---

## 3. 공정한 비교를 위한 규칙

1. **k6 는 Jenkins 서버에서** 실행합니다. 팀 서버에서 돌리면 k6 가 CPU 를 나눠 써서 서버 성능이 낮게 나옵니다.
2. **측정 전마다 `seed.sql` 을 다시 실행**합니다. 테스트 중에 링크와 클릭이 계속 늘어나기 때문입니다.
3. **한 번에 하나씩** 도입하고 측정합니다: 기준선 → +로드밸런서 → +캐시 → +Write-behind → +DB 복제 (5장)
4. **아키텍처 외의 설정은 바꾸지 않습니다** (uvicorn 워커 수, DB 연결 풀 크기 등). 바꾸면 효과의 원인을 구분할 수 없습니다.
5. **k6 버전을 고정**합니다. 처음 실행할 때 출력되는 버전으로 `K6_IMAGE=grafana/k6:<버전>` 을 지정하세요.
6. 핵심 비교값인 `stress`(mixed)는 **3번 돌려 중간값**을 씁니다. 나머지(`load`, `MIX=read`, `MIX=write`)는 1번씩 재고, 단계 간 차이가 애매하면 그때 더 잽니다.

---

## 4. 함께 기록할 서버 지표

k6 결과만으로는 **어디가 병목인지** 알 수 없습니다. 테스트하는 동안 아래 값을 함께 기록합니다.

| 대상 | 지표 | 확인 방법 |
| --- | --- | --- |
| k6 | RPS, p50 · p95 · p99, 에러율 | `results/*.json`, `results/*.html`(시간별 그래프), 실행 화면 |
| 백엔드 | 요청 수, 응답 시간, 통계 집계 시간 | Grafana Explore → Prometheus, `job="snip-api-dev"` (Pod 마다 수집. 5장 쿼리 참고) |
| 서버 | CPU, 메모리 | 각 서버에서 `top` (쿠버네티스 Pod 별 CPU 는 metrics-server 가 없어 아직 못 봅니다) |
| DB | 현재 연결 수 | 팀 서버에서 아래 명령 |

```bash
# DB 복제로 옮기기 전 (단일 PostgreSQL)
kubectl -n snip-dev exec snip-db-0 -c snip-db -- sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "select count(*) from pg_stat_activity"'
# 옮긴 뒤 (primary)
kubectl -n snip-dev exec "$(kubectl -n snip-dev get pod -l cnpg.io/instanceRole=primary -o name)" -c postgres -- \
  psql -d snip -c "select count(*) from pg_stat_activity"
```

> **아직 설정되지 않은 것**: 느린 쿼리 집계(`pg_stat_statements`)는 PostgreSQL 설정을 바꿔야 켜집니다. 통계 API 가 병목으로 보이면 그때 추가합니다.

---

## 5. 단계별 측정 (인프라 확장)

설계는 [`docs/infra.md`](../docs/infra.md) 5장입니다. 단계를 하나씩 켜며 같은 명령(2장)으로 재고, 라벨을 단계 이름으로 바꿉니다.
단계 전환은 팀 서버에서 `ops/k8s/app/stage.sh` 로 합니다 (개발 환경 전용).

| 단계 | 만드는 법 | 라벨 | 추가로 볼 것 |
| --- | --- | --- | --- |
| ① 기준선 (API 1, DB 1) | **`scale-out.sh dev` 를 돌리기 전에** 지금 상태 그대로 (2026-12-05 측정 완료) | `baseline` | |
| ② 로드 밸런서 + API 4 | `scale-out.sh dev` 후 `./stage.sh lb` (2026-12-05 측정 완료) | `lb` | Pod 별 요청 분배 |
| ③ + 읽기 캐시 | `./stage.sh cache` (2026-12-05 측정 완료) | `cache` | 캐시 적중률 |
| ④ + Write-behind | `./stage.sh full` (2026-12-06 측정 완료) | `writebehind` | 클릭 큐 길이 |
| ⑤ + DB 복제 | `migrate-db.sh dev` 후 `./stage.sh full` | `replica` | 복제 지연, failover 시간 |

```bash
# 팀 서버에서
cd ~/Snip-Backend/ops/k8s/app
./stage.sh status        # 지금 단계 확인 (측정 전에 꼭)
./stage.sh lb            # API 가 다시 뜬다 (1~2분)
```

- 단계를 바꾼 뒤에는 **데이터를 다시 채우고**(2장) 측정합니다.
- 측정이 끝나면 `./stage.sh full` 로 돌려 둡니다.

### 지표 (Grafana Explore → Prometheus)

개발 환경은 job 이름 끝에 `-dev` 가 붙습니다 (`snip-api-dev`, `snip-click-writer-dev`, `snip-db-dev`). 운영 경보에는 섞이지 않습니다.

| 보는 것 | 쿼리 |
| --- | --- |
| Pod 별 요청 분배 (②) | `sum by (pod) (rate(snip_http_requests_total{job="snip-api-dev"}[1m]))` |
| 캐시 적중률 (③) | `sum(rate(snip_redirect_cache_total{job="snip-api-dev", result="hit"}[5m])) / sum(rate(snip_redirect_cache_total{job="snip-api-dev", result=~"hit\|miss"}[5m]))` |
| 클릭 큐 길이 · 처리 속도 (④) | `max(snip_click_stream_length{job="snip-click-writer-dev"})`, `sum(rate(snip_click_writer_events_total{job="snip-click-writer-dev", result="saved"}[1m]))` |
| 큐를 못 써서 DB 에 바로 저장한 클릭 (④) | `sum(rate(snip_click_queue_total{job="snip-api-dev", result="fallback"}[1m]))` |
| 복제 지연 (⑤) | `max(cnpg_pg_replication_lag{job="snip-db-dev"})` |

### 주의
- **캐시 (③)**: 비어 있을 때와 채워진 뒤를 나눠 기록합니다. `seed` 직후가 빈 상태이고, `smoke` 로 데운 뒤가 채워진 상태입니다. ③에서는 클릭 저장이 아직 DB 로 바로 가므로 **읽기만** 줄어듭니다.
- **Write-behind (④)**: 클릭은 약 1초 늦게 DB 에 들어갑니다. 측정이 끝난 뒤 큐 길이가 0 으로 돌아오는지 확인합니다. 계속 쌓이면 click-writer 가 따라가지 못한 것이고, 이것도 결과입니다.
- **DB 복제 (⑤)**: 리다이렉트 · 생성 · 목록은 primary, **통계만 replica** 를 읽습니다. 그래서 효과는 주로 통계 API 와 primary 의 CPU 에서 보입니다. failover 는 측정 중 `kubectl -n snip-dev delete pod <primary>` 로 primary 를 죽이고, 에러가 난 시간(RTO)과 잃은 클릭 수(RPO)를 기록합니다.
- 같은 서버 5대 안에서의 결과입니다. **DB 가 먼저 한계에 도달하면** API 를 늘려도 RPS 가 오르지 않는데, 이것도 중요한 결과입니다.

---

## 6. 결과 정리

`results/*.json` 에서 값을 옮겨 적습니다. 확장 단계 행은 **도입한 뒤에** 채웁니다.

| 단계 | 최대 RPS (stress, mixed) | 리다이렉트 p95 (load) | 통계 p95 (load) | 읽기 최대 RPS | 쓰기 최대 RPS | 에러율 |
| --- | --- | --- | --- | --- | --- | --- |
| 기준선 (2026-12-05, k8s) | 약 210 | 7ms | 36ms | 약 215 | 약 175 | 0% |
| ② + 로드밸런서 · API 4 (2026-12-05) | 약 771 | 7ms | 28ms | 약 771 | 약 688 | 0% |
| ③ + 읽기 캐시 (2026-12-05) | 약 829 | 7ms | 30ms | 약 829 | 약 638 | 0% |
| ④ + Write-behind (2026-12-06) | 약 942 | 7ms | 32ms | 약 967 | 약 542 | 0% |
| ⑤ + DB 복제 | (나중에 구현) | | | | | |

- 최대 RPS: `stress` 가 중단된 시점의 초당 요청 수. 끝까지 통과하면 `MAX_RATE` 를 올려서 다시 측정합니다.
- 원본 결과와 해석: 기준선 [`reports/2026-12-05-baseline/`](reports/2026-12-05-baseline/README.md) · ② [`reports/2026-12-05-lb/`](reports/2026-12-05-lb/README.md) · ③ [`reports/2026-12-05-cache/`](reports/2026-12-05-cache/README.md) · ④ [`reports/2026-12-06-writebehind/`](reports/2026-12-06-writebehind/README.md).
- ② ~ ④의 한계는 **API Pod 마다 uvicorn 프로세스 1개의 CPU** 입니다 (③ · ④ 측정 중 서버 지표로 확인. DB · Redis · nginx 는 여유).
  ④는 클릭 저장을 요청 밖으로 빼 API · DB CPU 를 줄였기 때문에 같은 한계에서 처리량이 늘었습니다. stress(mixed)는 3회 중간값입니다.
- `results/` 는 커밋하지 않습니다. 발표·비교에 쓸 결과만 `reports/<날짜>-<단계>/` 로 옮겨 커밋합니다.

---

## 7. 장애 복구 측정 (RTO · RPO)

k6 는 "얼마나 빠른가"를 재고, `failover.py` 는 "**죽었을 때 얼마나 빨리 돌아오고, 무엇을 잃는가**"를 잽니다.
kubectl · python3 만 쓰며(추가 설치 없음), **개발 환경(snip-dev)만** 대상으로 합니다.

| 용어 | 뜻 | 이 스크립트가 재는 방법 |
| --- | --- | --- |
| RTO | 장애가 나서 다시 정상 응답할 때까지 걸린 시간 | Pod 삭제 시각 → 마지막 실패 뒤 첫 성공 시각 (읽기 · 쓰기 각각) |
| RPO | 장애로 잃은 데이터 | 링크: `201` 응답을 받은 링크가 DB 에 모두 있는가 / 클릭: `302` 응답 수 − DB 에 저장된 클릭 수 |

### 실행 (sogang004, kubectl 이 되는 서버)

```bash
cd ~/Snip-Backend && git pull
python3 loadtest/failover.py --target api --label baseline   # API Pod 강제 삭제
python3 loadtest/failover.py --target db  --label baseline   # DB Pod 강제 삭제 (시작 전 자동 백업)
```

- 동작: 측정용 사용자 · 링크를 만들고 → 읽기(초당 5건) · 쓰기(초당 2건) 요청을 계속 보내며 → 20초 뒤 Pod 를 `--grace-period=0 --force` 로 삭제 →
  새 Pod 가 뜨고 20초 동안 실패가 없으면 멈춤 → 결과를 `results/failover-<라벨>-<대상>-<시각>.md` (+ 요청 원본 `.tsv`) 로 저장 → 측정용 데이터 삭제.
- 2초 안에 응답이 없으면 실패로 셉니다 (사용자는 기다려 주지 않습니다).
- `--target redis` 는 Redis Sentinel 을 도입한 뒤에 씁니다. DB 복제(CloudNativePG)가 적용되면 `--target db` 는 자동으로 **현재 primary** 를 삭제합니다.
- 주요 옵션: `--before`(삭제 전 정상 구간, 20초) · `--stable`(복구 판정 구간, 20초) · `--max-after`(최대 대기, 300초) · `--graceful`(정상 종료로 삭제) · `--keep`(측정 데이터 남김) · `--yes`(확인 생략).

### 주의

- **k6 측정과 동시에 돌리지 않습니다.** Pod 를 지우면 k6 결과가 망가집니다. k6 기준선을 모두 잰 뒤 따로 실행합니다.
  (부하 중 장애를 보고 싶다면 sogang012 에서 `TEST_TYPE=load` 를 먼저 시작하고 실행하되, 그 k6 결과는 기준선 표에 넣지 않습니다.)
- 기준선(API 1개 · DB 1개)에서는 Pod 가 다시 뜰 때까지 **서비스 전체가 멈추는 것이 정상**입니다. 그 시간이 기준선 RTO 입니다.
  확장 후(API 여러 개 · DB 복제)에는 같은 명령으로 RTO 가 얼마나 줄었는지 비교합니다.
- 기준선의 클릭은 리다이렉트 응답을 보낸 **직후** 백그라운드 작업으로 DB 에 저장됩니다. 그래서 API Pod 를 강제 삭제하면
  응답은 나갔지만 저장 전이던 클릭 몇 건을 잃을 수 있고, 이것이 기준선의 클릭 RPO 입니다.
  확장 후 클릭을 Redis 에 모았다가 저장(write-behind)하게 되면 Redis 장애 때 잃는 클릭 수도 함께 비교합니다.
- 결과 표:

| 단계 | 대상 | RTO 읽기 | RTO 쓰기 | 링크 유실 | 클릭 유실 |
| --- | --- | --- | --- | --- | --- |
| 기준선 | api | 9.3초 | 9.4초 | 0 | 0 |
| 기준선 | db | 2.1초 | 2.4초 | 0 | 0 |
| ② lb (API 4) | api | 2.1초 (실패 1건) | 0초 | 0 | 0 |
| ③ cache | api | 0초 | 0초 | 0 | 0 |
| ③ cache | redis | 0초 (최대 응답 110ms) | 0초 | 0 | 0 |
| ④ writebehind | api | 0초 | 0초 | 0 | 0 |
| ④ writebehind | redis | 0초 | 0초 | 0 | 0 |
| ④ writebehind | db | **0초 (리다이렉트 실패 0)** | 1.4초 | 0 | 0 (81초 늦게 저장 2건) |


---

## 8. 추가 실험: API 병목을 없애면 (uvicorn worker 2개)

② ~ ④의 한계는 **API Pod 마다 uvicorn 프로세스 1개의 CPU**였습니다 (③ · ④ 서버 지표). 그래서 DB 부담을 줄이는 ④ Write-behind 의 효과가
처리량에는 +14% 로만 나타났습니다. 이 실험은 Pod 마다 프로세스를 2개 띄워 API 의 한계를 올린 뒤, **③과 ④를 다시 비교**합니다.
병목이 DB 로 옮겨 가면 ④의 효과가 처리량에서 더 크게 보일 것으로 예상합니다.

- 본 측정(6장 표)과 **조건이 다르므로** 결과는 이 장의 표에만 적습니다. 라벨은 `cache-w2`, `writebehind-w2`.
- 바뀌는 것은 CPU 를 쓰는 프로세스 수뿐입니다. worker 마다 DB 연결 풀이 생기므로 `stage.sh workers` 가 풀을 줄여
  **Pod 당 연결(= 동시 처리 요청) 수를 약 15 로 유지**합니다 (worker 2개 × 7 = 14).
- `DB_POOL_SIZE` · `DB_MAX_OVERFLOW` 를 읽는 백엔드 이미지가 dev 에 배포된 뒤에 합니다. 그 전 이미지는 이 값을 무시해 worker 마다 15개를 엽니다.

### 준비 (sogang004)

```bash
# 워커 노드의 CPU 수: 2 이상이어야 worker 2개가 실제로 나란히 돈다
kubectl get nodes -o custom-columns=NAME:.metadata.name,CPU:.status.capacity.cpu
# DB 연결 한도: API 4 × 14 + click-writer 2 × 15 = 최대 86 보다 커야 한다
kubectl -n snip-dev exec snip-db-0 -c snip-db -- sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "show max_connections"'
```

### 순서

```bash
cd ~/Snip-Backend/ops/k8s/app
./stage.sh cache && ./stage.sh workers 2     # ③ + worker 2개. status 의 마지막 줄: worker 2개 × DB 연결 7 = 14
# 측정마다 seed → sogang012 에서 ./loadtest/run.sh stress cache-w2        (mixed 3회, 1회차는 monitor 로그와 함께)
./stage.sh full                              # ④ + worker 2개 (workers 설정은 그대로 남는다)
# 측정마다 seed → sogang012 에서 ./loadtest/run.sh stress writebehind-w2   (mixed 3회, 1회차는 monitor 로그와 함께)
./stage.sh workers 1                         # 끝나면 원래대로 (④, worker 1개)
```

- monitor 로그는 5장의 명령 그대로 씁니다. **Pod CPU(`kubectl top`)는 정확**하지만, API 의 `/metrics` 는 요청을 받은 worker 하나의 값만 보여 줍니다
  (`snip_db_pool_connections_in_use` 는 Pod 전체의 절반 정도). DB 쪽 판단은 DB CPU 와 `pg_stat_activity` 로 합니다.
- 병목이 정말 DB 로 옮겨 갔는지 확인할 것: 한계 직전 API Pod CPU 가 2코어(2,000m)에 닿기 **전에** 멈추는지, DB CPU · `active` 연결이 ③ · ④보다 높은지.

### 결과

| 조건 | mixed 최대 RPS (3회 중간값) | 한계 직전 API CPU (Pod 당) | 한계 직전 DB CPU | 비고 |
| --- | --- | --- | --- | --- |
| ③ cache, worker 1 (본 측정) | 약 829 | 약 1,100 ~ 1,300m | 약 1,000 ~ 1,300m | 병목: API CPU |
| ④ writebehind, worker 1 (본 측정) | 약 942 | 약 1,100m | 약 750 ~ 960m | 병목: API CPU |
| ③ cache, worker 2 | | | | |
| ④ writebehind, worker 2 | | | | |
