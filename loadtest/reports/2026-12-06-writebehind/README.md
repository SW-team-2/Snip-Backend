# ④ + Write-behind (2026-12-05 ~ 06)

[③ 읽기 캐시](../2026-12-05-cache/README.md)에 **Write-behind** 를 더한 상태입니다. 리다이렉트의 클릭을 DB 에 바로 쓰지 않고
Redis Stream(`snip:clicks`)에 넣으면, click-writer 2개가 묶어서 DB 에 저장합니다. DB 는 아직 1개입니다 (⑤ DB 복제는 나중에 구현).

## 조건

| 항목 | 값 |
| --- | --- |
| 구조 | Gateway nginx 2개 → API Pod 4개 → PostgreSQL 1개 · Redis master 1 + replica 2 · click-writer 2개 |
| 단계 | `stage.sh full` (캐시 켬, `CLICK_WRITE_MODE=stream`) |
| 앱 설정 · 데이터 · k6 | ② · ③과 같음 (풀 5 + 10, 동시 처리 15, seed 10000 / 500000 / 3, `grafana/k6:2.3.0` on sogang012) |
| 반복 | `stress`(mixed) 3회 → 중간값, 나머지 1회 |
| 서버 지표 | stress mixed 3회차 동안 5초마다 Pod CPU, API 의 DB 연결 사용 수, 클릭 큐 길이, DB 활성 연결 수 (`monitor-stress-mixed-3.log`) |

## 결과

| 파일 | 테스트 | 요청 수 | 실패 | 결과 |
| --- | --- | --- | --- | --- |
| `load-mixed.json` | load, mixed, 초당 120 · 10분 | 72,003 | 0% | 리다이렉트 p95 7ms (중간값 3.7ms), 통계 p95 32ms, 생성 p95 14ms, 목록 p95 17ms |
| `stress-mixed-1.json` | stress, mixed (1회차) | 214,948 | 0% | 초당 약 930 에서 리다이렉트 p95 기준(300ms) 초과로 중단 |
| `stress-mixed-2.json` | stress, mixed (2회차) | 231,880 | 0% | 초당 약 967 에서 중단 (같은 이유) |
| `stress-mixed-3.json` | stress, mixed (3회차) | 221,013 | 0% | 초당 약 942 에서 중단 (같은 이유) |
| `stress-read.json` | stress, read | 232,090 | 0% | 초당 약 967 에서 리다이렉트 p95 기준 초과로 중단 |
| `stress-write.json` | stress, write | 78,749 | 0% | 초당 약 542 에서 링크 생성 p95 기준(500ms) 초과로 중단 |
| `*.html` | load · stress-mixed 3회차 · stress-write 의 시간별 그래프 | | | 브라우저로 열기 |

**요약 (README 6장 표에 옮긴 값)**: mixed 최대 RPS **942** (3회 930 ~ 967) · 읽기 **967** · 쓰기 **542** · load 리다이렉트 p95 **7ms** · 통계 p95 **32ms** · 에러율 **0%**

| | 기준선 | ② lb | ③ cache | ④ writebehind | ③ → ④ |
| --- | --- | --- | --- | --- | --- |
| mixed 최대 RPS | 210 | 771 | 829 | **942** | **+14%** |
| 읽기 최대 RPS | 215 | 771 | 829 | **967** | +17% |
| 쓰기 최대 RPS | 175 | 688 | 638 | 542 | 아래 참고 |
| load 리다이렉트 중간값 / p95 | 3.5 / 7ms | 5.2 / 7ms | 3.7 / 7ms | 3.7 / 7ms | 같음 |

- **쓰기 한계의 하락(688 → 638 → 542)은 원인을 확인하지 못했습니다.** 링크 생성 경로는 ③ · ④ 기능(캐시 · 클릭 큐)과 관계가 없고,
  DB 테이블 부풀림도 아니었습니다 (측정 뒤 `n_dead_tup` clicks 403건 · urls 164건). 단계마다 1회만 쟀으므로 측정의 흔들림일 수 있습니다.
  쓰기 한계는 단계 비교의 핵심 값이 아니어서 다시 재지 않았습니다.

## 같은 부하에서 CPU 비교 (③ → ④)

③(`monitor-stress-mixed-1.log`)과 ④(`monitor-stress-mixed-3.log`)에서 stress 시작 후 같은 시각, 즉 **같은 목표 부하**의 값입니다.

| 초당 요청 | API CPU (Pod 당) | DB CPU |
| --- | --- | --- |
| 500 | 약 535m → **약 475m** (−11%) | 410m → **385m** (−6%) |
| 750 | 약 935m → **약 800m** (−15%) | 750m → **560m** (−25%) |

- 클릭을 요청 안에서 DB 에 쓰지 않으므로 **API 의 일도 DB 의 일도 줄었습니다.** 그래서 같은 한계(API Pod 당 약 1코어)에 더 늦게 닿아 처리량이 14% 늘었습니다.
  한계 직전 API CPU 는 4개 모두 약 1,100m 로, 병목은 ② · ③과 같이 **API Pod 의 CPU** 입니다.
- 클릭 큐 길이는 **최대 12건**이었습니다. click-writer 2개(각 약 310m)가 바로 비워 클릭 저장이 밀리지 않았습니다.
- API 의 DB 연결 사용은 대부분 0 ~ 5 / 15, DB 활성 연결은 1 ~ 7개로 DB 에는 여유가 있습니다.

## 장애 복구 (RTO · RPO)

`failover.py --label writebehind` (sogang004, 01:10 ~ 01:22). 부하 없이 읽기 초당 5건 · 쓰기 초당 2건을 보내면서 Pod 를 강제 삭제했습니다.

| 대상 | RTO 읽기 | RTO 쓰기 | 실패 요청 (읽기 / 쓰기) | 링크 유실 | 클릭 유실 | 파일 |
| --- | --- | --- | --- | --- | --- | --- |
| api | 0초 | 0초 | 0/101, 0/40 | 0 / 81건 | 0 / 202건 | `failover-api.md` (+ `.tsv`) |
| redis (master) | 0초 | 0초 | 0/100, 0/40 | 0 / 81건 | 0 / 201건 | `failover-redis.md` (+ `.tsv`) |
| **db** | **0초** | 1.4초 | **0/106**, 2/42 | 0 / 81건 | 0 / 207건 (아래 참고) | `failover-db.md` (+ `.tsv`) |

- **DB 가 죽어도 리다이렉트는 한 건도 실패하지 않았습니다.** 링크는 캐시에서 읽고 클릭은 큐에 쌓아 두기 때문입니다.
  기준선에서는 DB 장애 동안 리다이렉트도 실패했습니다. 사용자가 링크를 누르는 기능이 DB 와 분리된 것이 ④의 가장 큰 효과입니다.
- 링크 생성은 DB 가 필요하므로 2건 실패했습니다. 기준선처럼 2초 동안 매달리지 않고 곧바로 500 으로 실패해 1.4초 만에 다시 성공했습니다.
- **클릭 유실 0**: `failover-db.md` 에는 "2건 유실"로 적혀 있지만 측정 도구의 오류입니다. DB 가 사라진 순간 click-writer 가 읽어 간 2건이
  저장에 실패해 큐에 pending 으로 남았고, 81초 뒤 다시 처리됐습니다 (pending 은 60초가 지나야 다시 가져감). `failover.py` 는 그 전에
  "더 오지 않는다"고 판단해 세었고, 측정 데이터를 지운 뒤라 81초 뒤의 2건은 링크가 없어 버려졌습니다. click-writer 로그:

  ```
  01:22:41  click writer step failed, retrying   (psycopg2.OperationalError: could not translate host name "db")
  01:22:42  click writer recovered
  01:24:02  reclaimed 2 pending click events
  ```

  `failover.py` 는 이후 큐(`snip:clicks`)가 빌 때까지 기다리도록 고쳤습니다.
- **Redis master 장애**: ③과 같이 실패 0건입니다. click-writer 는 Redis 연결이 약 2초 끊겼다가 스스로 복구했고 클릭 유실은 없었습니다.
  다만 Sentinel 로그에 `sdown` · `switch-master` 가 없어, 지운 master 가 5초(`down-after-milliseconds`) 안에 다시 떠 **replica 승격 없이** 돌아온 것입니다.
  master 가 오래 죽어 replica 가 승격되는 경우(이때 아직 복제되지 않은 큐의 클릭을 잃을 수 있음)는 측정하지 않았습니다.
