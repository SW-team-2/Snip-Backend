# 장애 시나리오 (#31)

운영 환경에 **일부러 장애를 만들어** 감지 → AI 분석 → Discord 보고 → (승인) → 복구 흐름이 실제로 동작하는지 확인한다.
스크립트는 팀 서버에서 실행하고, 끝나면(Ctrl-C 포함) **장애를 원상 복구하고 시나리오 데이터를 지운다.**

| 시나리오 | 장애 | 울리는 알림 | AI 에게 기대하는 판단 | 운영 영향 (최대) |
| --- | --- | --- | --- | --- |
| [1 잘못된 배포](#시나리오-1--잘못된-배포) `s1-bad-deploy.sh` | 리다이렉트에 버그가 있는 이미지 배포 | `SnipHigh5xxRate` | 직전 배포가 원인 → **롤백 권장**, 승인하면 복구 | 단축 URL 리다이렉트 실패, 승인까지 (약 5~15분) |
| [2 DB 중지](#시나리오-2--db-중지) `s2-db-down.sh` | `snip-db` 중지 | `SnipHigh5xxRate` | DB 연결 실패가 원인 → **롤백 비권장** | API 전체 500, 보고까지 (약 5분) |
| [3 부하](#시나리오-3--부하) `s3-load.sh` | k6 로 리다이렉트 초당 300건 | `SnipRedirectLatencyHigh` | 요청 급증 · DB 연결 포화 → **관찰**, 롤백 비권장 | 응답 지연, 공용 서버 CPU 사용, 보고까지 (약 8~12분) |

결과는 `~/snip-scenario-results/` 에 시나리오마다 남는다 → [결과 기록](#결과-기록).

## 실행 전에

### 1) 팀 공지 (필수)

운영 서비스와 **공용 서버**에 영향을 준다. 실행 시간대를 팀과 정하고 미리 알린다. 공지 예시:

> 📢 **[운영 장애 시나리오 테스트]** `11/xx(x) 14:00~14:40`
> 장애 대응 자동화(#24) 검증을 위해 운영 환경에 일부러 장애를 냅니다. 이 시간 동안 단축 URL 이 실패하거나 느려질 수 있습니다.
> - 14:00 시나리오 1 (잘못된 배포 → 롤백 승인)
> - 14:15 시나리오 2 (DB 중지)
> - 14:25 시나리오 3 (부하. 공용 서버 CPU 를 씁니다)
> 이 시간에는 `deploy` 브랜치 push(운영 배포)를 하지 말아 주세요. #monitoring 채널에 보고가 올라옵니다.

시나리오끼리는 **알림이 해결된 뒤**(보통 5분 안팎) 실행한다. 스크립트가 firing 중인 알림이 있으면 시작하지 않는다.

### 2) 서버에 복사

```bash
# 로컬(레포 루트)에서
rsync -av ops/scenarios/ <계정>@<팀서버>:~/snip-scenarios/
```

### 3) 준비 상태 확인 (서버)

| 확인 | 명령 |
| --- | --- |
| 모니터링 · 에이전트가 떠 있다 | `docker ps --format '{{.Names}}' \| grep -E 'snip-(prometheus\|alertmanager\|ops-agent\|ops-runner)'` |
| 롤백 승인이 켜져 있다 (시나리오 1) | `docker logs snip-ops-agent 2>&1 \| grep 'rollback approval enabled'` |
| 지금 운영 태그가 배포 이력에 있다 (시나리오 1) | `~/snip-backend/deployctl.sh history 5` |
| 승인할 사람이 Discord 에서 승인 역할을 가지고 있다 | `agent.env` 의 `DISCORD_APPROVER_ROLE_ID` |

`docker` · `python3`(3.10 이상) · `flock` 이 필요하다 (Ubuntu 기본 포함). 서버 python3 에 따로 설치할 패키지는 없다.

## 시나리오 1 — 잘못된 배포

```bash
cd ~/snip-scenarios && ./s1-bad-deploy.sh
```

1. 지금 운영 이미지(`prod-N`)에 **버그 한 줄**을 넣은 이미지 `prod-N-s1` 을 서버에서만 만든다. 리다이렉트가 없는 속성(`url.original_link`)을 읽어 `AttributeError` 로 500 이 난다. Git · Jenkins · Docker Hub 는 거치지 않는다.
2. 시나리오 링크를 만들고 정상 트래픽(초당 2건)을 1분 흘린다.
3. Jenkins 배포와 같은 방식으로 `prod-N-s1` 을 배포하고 **배포 이력에 기록**한다. `/healthz` 는 리다이렉트를 거치지 않아 통과한다 (실제로도 이렇게 놓친다).
4. `SnipHigh5xxRate` → AI 분석 → Discord 보고를 기다린다.
5. **Discord 보고의 [롤백 승인] 을 누른다.** 에이전트가 `deployctl.sh rollback prod-N` 을 실행하고 스레드에 결과 · 5분 뒤 에러율을 올린다.
6. 스크립트가 원래 이미지로 돌아온 것과 리다이렉트 정상(302)을 확인하고, 3분 더 지켜본 뒤 정리한다.

**확인할 것:** 분석의 권장 조치가 `rollback`, 롤백 대상이 `prod-N`, 근거에 직전 배포와 `AttributeError`(`/{code}`)가 들어 있는지.
**승인을 15분(`APPROVAL_TIMEOUT`) 안에 누르지 않거나 Ctrl-C 로 끝내면** 스크립트가 직접 `prod-N` 으로 롤백한다.
배포 이력에는 `prod-N-s1` 배포와 롤백이 남는다 (지우지 않는다. 시나리오 기록이다).

## 시나리오 2 — DB 중지

```bash
cd ~/snip-scenarios && ./s2-db-down.sh
```

1. 정상 트래픽을 1분 흘린 뒤 `snip-db` 를 멈춘다. 리다이렉트 · 통계는 500, `/healthz` 는 503 이 된다.
2. `SnipHigh5xxRate` → AI 분석 → Discord 보고를 기다리고, 보고가 오면 30초 뒤 DB 를 다시 켠다.
3. API 가 정상 응답하는 것을 확인하고 3분 더 지켜본 뒤 정리한다.

**확인할 것:** 원인에 DB 연결 실패(`OperationalError`)와 `snip-db` 재시작이 들어 있고, 권장 조치가 `rollback` 이 **아닌지**.
롤백 버튼이 붙었다면 **[거절]** 을 누르고 결과에 "오판" 으로 기록한다 (프롬프트 개선 근거).
알림 · 보고가 오지 않아도 최대 약 15분(`ALERT_TIMEOUT` + `REPORT_TIMEOUT`) 뒤 DB 를 켠다. Ctrl-C 로 끝내도 DB 는 켜진다.
DB 가 멈춘 동안의 클릭은 저장되지 않으므로 `SnipClickRecordFailures` 도 울릴 수 있다 (정상).

## 시나리오 3 — 부하

```bash
cd ~/snip-scenarios && ./s3-load.sh                 # 초당 300건
LOAD_RATE=400 ./s3-load.sh                          # 알림이 안 울리면 올린다
```

1. 시나리오 링크로 k6(`grafana/k6:2.3.0`) 리다이렉트 부하를 보낸다. 기준선 측정(`loadtest/reports/2026-12-05-baseline/`)에서 리다이렉트 한계가 초당 약 210건이라, 300건이면 요청이 동시 처리 제한(DB 연결 15개)에서 줄을 서며 느려진다.
2. `SnipRedirectLatencyHigh`(p95 > 300ms 가 **5분** 지속) → AI 분석 → Discord 보고를 기다리고, 보고가 오면 바로 부하를 멈춘다.
3. 응답이 다시 빨라진 것을 확인하고 정리한다. 부하로 쌓인 클릭(수만 건)도 지운다.

**확인할 것:** 원인에 요청 수 급증 · `db_pool` 포화가 인용되고, 배포 · 코드 문제로 오판하지 않는지 (권장 조치 `observe`/`none`).
보고가 오지 않아도 12분(`LOAD_MAX_MINUTES`) 뒤 부하가 멈춘다. k6 요약(요청 수 · 응답 시간)은 결과 폴더의 `*.k6.txt`.

## 결과 기록

스크립트가 끝나면 `~/snip-scenario-results/<시나리오>-<시각>.md` 가 만들어진다.

- **타임라인** — 시나리오 사건(장애 시작 · 복구), Prometheus 알림 firing, 에이전트 로그(알림 수신 · 분석 완료 · 보고 · 승인), 배포 이력을 시각순으로
- **소요 시간** — 장애 시작부터 알림 firing · 에이전트 수신 · 분석 완료 · Discord 보고 · 롤백 승인 · 복구 확인까지
- **AI 보고 내용** — 에이전트가 남긴 분석 결과(JSON: 원인, 근거, 권장 조치, 롤백 태그, 신뢰도)

알림 해결 보고 등은 스크립트가 끝난 뒤 올 수 있다. 몇 분 뒤 다시 만든다:

```bash
./timeline.sh ~/snip-scenario-results/s1-bad-deploy-<시각>.events.tsv
```

Discord 보고 화면(분석 · 승인 · 스레드)은 캡처해 같은 폴더에 둔다. 이슈 #31 에는 아래 표로 요약한다.

| 시나리오 | 실행 시각 | 알림 firing | Discord 보고 | 승인 · 복구 | AI 판단 (원인 / 권장 조치 / 신뢰도) | 기대와 일치 | 비고 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 잘못된 배포 | | +분:초 | +분:초 | +분:초 | | ✅ / ❌ | |
| 2 DB 중지 | | | | (해당 없음) | | | |
| 3 부하 | | | | (해당 없음) | | | |

## 설정 (환경변수)

| 변수 | 기본값 | 내용 |
| --- | --- | --- |
| `DEPLOY_DIR` | `~/snip-backend` | 운영 배포 폴더 |
| `API_URL` | `http://localhost:8000` | 운영 API |
| `RESULTS_DIR` | `~/snip-scenario-results` | 결과 폴더 |
| `TRAFFIC_RPS` | `2` | 시나리오 1 · 2 의 배경 트래픽. 알림 규칙은 분당 3건 이상일 때만 판단한다 |
| `BASELINE_SECONDS` | `60` | 장애 전 정상 트래픽 시간 |
| `ALERT_TIMEOUT` · `REPORT_TIMEOUT` | `600` · `300` (시나리오 3 은 `660`) | 알림 · 보고를 기다리는 최대 초 |
| `APPROVAL_TIMEOUT` | `900` | 시나리오 1 승인을 기다리는 최대 초. 지나면 스크립트가 롤백 |
| `LOAD_RATE` · `LOAD_MAX_MINUTES` | `300` · `12` | 시나리오 3 부하 |
| `YES=1` | | 확인 질문을 건너뛴다 |
| `IGNORE_FIRING` | | 시작 전 점검에서 무시할 firing 알림 이름 (공백 구분) |

## 비정상 종료 뒤 정리

스크립트는 끝날 때 정리하지만, 서버 재부팅 등으로 정리를 못 했다면:

```bash
cd ~/snip-scenarios && ./cleanup.sh     # 시나리오 사용자 데이터 · k6 컨테이너 · 실행 중이 아닌 *-s1 이미지 삭제
docker inspect -f '{{.State.Running}}' snip-db              # false 면: cd ~/snip-backend && docker compose up -d --wait db
grep APP_IMAGE ~/snip-backend/.env                          # *-s1 이면: cd ~/snip-backend && ./deployctl.sh rollback <prod-N>
```

시나리오 데이터는 사용자 `ops-scenario`(`SCENARIO_USER`) 의 링크 · 클릭이다. 직접 지우려면 `lib.sh` 의 `cleanup_data` SQL 을 쓴다.

## 검증

스크립트는 로컬에 운영과 같은 구성(`snip-api` · `snip-db` · `snip_default` · Prometheus · Alertmanager · 배포 이력)을 띄우고
리눅스 컨테이너에서 실행해 확인했다 (AI 에이전트는 Claude 키가 없어 제외 → 보고 대기는 시간 초과 경로로 확인).

- 시나리오 1: 버그 배포 → `SnipHigh5xxRate` firing(+2분 35초) → 승인 없음 → 스크립트 롤백 → 리다이렉트 302 확인 → 버그 이미지 · 데이터 삭제
- 시나리오 2: DB 중지 → firing(+2분 25초) → DB 재시작 → 복구 확인 → 데이터 삭제
- 시나리오 3: k6 초당 50건 실행 · 요약 저장 · 중지 → 클릭 삭제 (지연 알림은 5분 지속 조건이라 짧은 실행에서는 시간 초과 경로만 확인)
- 장애 중 Ctrl-C: 시나리오 1 은 원래 이미지로 롤백, 시나리오 2 는 DB 재시작까지 확인
- 복구 판정은 `/healthz` 만 보지 않는다 (시나리오 1 은 장애 중에도 200). 리다이렉트 302 까지 확인하는지 검증했다
