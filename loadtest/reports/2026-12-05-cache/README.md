# ③ + 읽기 캐시 (2026-12-05)

[② 로드 밸런서 + API 4](../2026-12-05-lb/README.md)에 **Redis 읽기 캐시(cache-aside, Sentinel 3개)** 를 더한 상태입니다. 클릭은 아직 DB 에 바로 저장합니다.

## 조건

| 항목 | 값 |
| --- | --- |
| 대상 | 개발 환경 `snip-dev` (쿠버네티스, Gateway NodePort 8888) |
| 구조 | Gateway nginx 2개 (sogang004) → API Pod 4개 (워커 4대) → PostgreSQL Pod 1개 · Redis master 1 + replica 2 (sogang011 · 013 · 014) |
| 단계 | `stage.sh cache` (링크 조회 캐시 켬, 클릭은 DB 에 바로 저장) |
| 앱 설정 · 데이터 · k6 | ②와 같음 (풀 5 + 10, 동시 처리 15, seed 10000 / 500000 / 3, `grafana/k6:2.3.0` on sogang012) |
| 반복 | `stress`(mixed) 3회 → 중간값, 나머지 1회 |
| 서버 지표 | stress mixed 1회차 동안 5초마다 Pod CPU(`kubectl top`), API 의 DB 연결 사용 수, DB 활성 연결 수를 기록 (`monitor-stress-mixed-1.log`) |

`stress-mixed-1`, `stress-read`, `stress-write` 는 k6 실행 때 라벨을 바꾸지 않아 원래 파일 이름이 `baseline-*` 였습니다.
`stage.sh cache` 뒤(API Pod 가 새로 뜬 뒤)에 잰 것이고, 측정 중 Redis master CPU 가 부하에 따라 오르는 것으로 캐시 사용을 확인했습니다.

## 결과

| 파일 | 테스트 | 요청 수 | 실패 | 결과 |
| --- | --- | --- | --- | --- |
| `load-mixed.json` | load, mixed, 초당 120 · 10분 | 72,002 | 0% | 리다이렉트 p95 7ms (중간값 3.7ms), 통계 p95 30ms, 생성 p95 13ms, 목록 p95 16ms |
| `stress-mixed-1.json` | stress, mixed (1회차) | 172,719 | 0% | 초당 약 829 에서 리다이렉트 p95 기준(300ms) 초과로 중단 |
| `stress-mixed-2.json` | stress, mixed (2회차) | 151,711 | 0% | 초당 약 775 에서 중단 (같은 이유) |
| `stress-mixed-3.json` | stress, mixed (3회차) | 174,823 | 0% | 초당 약 834 에서 중단 (같은 이유) |
| `stress-read.json` | stress, read | 173,110 | 0% | 초당 약 829 에서 리다이렉트 p95 기준 초과로 중단 |
| `stress-write.json` | stress, write | 105,661 | 0% | 초당 약 638 에서 링크 생성 p95 기준(500ms) 초과로 중단 |
| `*.html` | load · stress-mixed 1회차 · stress-write 의 시간별 그래프 | | | 브라우저로 열기 |

**요약 (README 6장 표에 옮긴 값)**: mixed 최대 RPS **829** (3회 775 ~ 834) · 읽기 **829** · 쓰기 **638** · load 리다이렉트 p95 **7ms** · 통계 p95 **30ms** · 에러율 **0%**

| | 기준선 | ② lb | ③ cache | ② → ③ |
| --- | --- | --- | --- | --- |
| mixed 최대 RPS | 210 | 771 | 829 | +8% |
| 읽기 최대 RPS | 215 | 771 | 829 | +8% |
| 쓰기 최대 RPS | 175 | 688 | 638 | −7% (캐시와 무관, 1회 측정의 흔들림) |
| load 리다이렉트 중간값 / p95 | 3.5 / 7ms | 5.2 / 7ms | **3.7** / 7ms | 중간값 −30% |

- mixed 2회차(775)가 다른 두 번(829, 834)보다 낮습니다. 3회 중간값을 쓰는 이유입니다.

## 병목: API Pod 의 CPU (uvicorn 프로세스 1개)

`monitor-stress-mixed-1.log` 에서 중단 직전(21:52, 초당 약 820)의 값입니다.

| 항목 | 값 | 의미 |
| --- | --- | --- |
| API Pod CPU (4개 각각) | **1,120 ~ 1,340m** | 부하를 올리는 동안 4개가 고르게 올라 프로세스 1개가 쓸 수 있는 약 1코어에 닿음 |
| API 의 DB 연결 사용 | 대부분 0 ~ 4 / 15 (순간 최대 10) | 연결이 남음. DB 를 기다리지 않음 |
| DB 에서 일하는 연결 (`active`) | 1 ~ 5개 | DB 에 줄이 생기지 않음 |
| DB CPU | 990 ~ 1,330m | 일은 하지만 응답이 빨라 병목이 아님 |
| Gateway nginx (2개) | 각 약 95m | 여유 |
| Redis master | 약 70m | 여유 |

- **한계를 정하는 것은 API Pod 마다 하나인 uvicorn 프로세스의 CPU 입니다.** DB · Redis · nginx 는 모두 여유가 있었습니다.
- 캐시는 리다이렉트의 링크 조회를 DB 대신 Redis 에서 하게 하므로 **응답 시간**(중간값 5.2 → 3.7ms)은 줄었습니다.
  하지만 줄어든 것은 원래 병목이 아니던 DB 쪽 일이라 **처리량은 8%만** 늘었습니다. API 가 요청마다 하는 Python 작업(라우팅, 응답 생성, 클릭 저장 호출)은 그대로입니다.
- ②(API 4개, 캐시 없음)는 지표를 기록하지 않았지만 같은 구조이므로 같은 병목으로 봅니다. 기준선 → ②가 3.7배로 거의 Pod 수만큼 늘어난 것도 이와 맞습니다.
- 따라서 ④ Write-behind · ⑤ DB 복제도 DB 부담을 줄이는 기능이라 **처리량보다는 응답 시간, DB 부하, 장애 내성**에서 효과를 봐야 합니다.
  처리량을 더 늘리려면 Pod 수 또는 Pod 당 uvicorn worker 수를 늘려야 합니다.

## 장애 복구 (RTO · RPO)

`failover.py --label cache` (sogang004, 23:45 · 23:46). 부하 없이 읽기 초당 5건 · 쓰기 초당 2건을 보내면서 Pod 를 강제 삭제했습니다.

| 대상 | RTO 읽기 | RTO 쓰기 | 실패 요청 | 링크 유실 | 클릭 유실 | 장애 중 최대 응답 | 파일 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| api | 0초 | 0초 | 0/100, 0/40 | 0 / 81건 | 0 / 201건 | 144ms | `failover-api.md` (+ `.tsv`) |
| redis (master) | 0초 | 0초 | 0/100, 0/40 | 0 / 81건 | 0 / 201건 | 110ms | `failover-redis.md` (+ `.tsv`) |

- **API**: ②에서는 삭제된 Pod 가 처리하던 요청 1건이 실패했지만, 이번에는 그 순간 그 Pod 로 간 요청이 없어 실패가 0건이었습니다.
  ②와 ③의 차이가 아니라 타이밍 차이입니다. 결론은 같습니다: **API Pod 하나가 죽어도 서비스는 멈추지 않습니다.**
- **Redis**: master(`snip-redis-0`)를 지워도 **실패 0건**입니다. 캐시는 있으면 쓰고 없으면 DB 에서 읽기 때문입니다.
  장애 직후 리다이렉트 5건이 약 110ms 걸렸습니다 (평소 6ms). Redis 연결을 기다리다 포기하고 DB 에서 읽은 요청입니다.
- 측정 끝(+20초)에도 master 는 `snip-redis-0` 이었습니다. Sentinel 이 장애로 판정하는 5초(`down-after-milliseconds`) 안에
  Pod 가 다시 떠서 replica 승격 없이 돌아온 것으로 봅니다. 승격(failover) 자체는 이 측정으로 확인하지 못했습니다.
  ④에서는 클릭 큐가 Redis 에 있으므로 Sentinel 로그(`switch-master`)를 함께 확인합니다.
- **RPO 0**: 두 경우 모두 생성 성공 응답을 받은 링크와 리다이렉트된 클릭이 모두 DB 에 있었습니다 (③은 클릭을 아직 DB 에 바로 씀).
