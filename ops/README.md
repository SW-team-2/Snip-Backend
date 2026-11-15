# 운영 자동화 (AI 기반 장애 대응, #24)

운영(prod) 장애를 **감지**하고, AI(Claude)가 **원인을 분석해 Discord 로 보고**하며, 롤백이 필요하면 **사람이 승인한 뒤에만** 실행한다.
AI 는 정해진 읽기 전용 도구로 조사하고 조치를 **제안**만 한다. 실제 실행은 연동된 애플리케이션이 한다.

```
                 ┌──────────────────── 팀 서버 (공용, docker compose) ─────────────────────┐
  방문자 ──▶ snip-api ── snip-db              (~/snip-backend, Jenkins 가 배포)          │
               │ /metrics     │ 로그                                                    │
               ▼              ▼                                                          │
         snip-prometheus   snip-alloy ──▶ snip-loki          snip-grafana (:3000)        │
               │ 알림 규칙                                                              │
               ▼                                                                         │
         snip-alertmanager ──▶ snip-ops-agent ──▶ Claude API (원인 분석)                 │
               │ (안전망)          │   │                                                  │
               │                   │   └──▶ snip-ops-mcp (읽기 도구 4종) ─▶ Docker(조회) · Loki · Prometheus · 배포 이력
               │                   │                                                      │
               │                   ├──▶ Discord 봇: 분석 보고 + [롤백 승인]/[거절]        │
               │                   │                    │ 승인한 사람만                   │
               │                   └──▶ snip-ops-runner ◀┘ 일회용 승인 토큰               │
               │                          └─ deployctl.sh rollback ─▶ snip-api 이미지 교체│
               └──▶ Discord webhook (에이전트에 전달 실패 시)                             │
                 └─────────────────────────────────────────────────────────────────────────┘
```

## 문서 지도

| 폴더 | 내용 | 서버 위치 · 배포 방법 | 문서 |
| --- | --- | --- | --- |
| `ops/monitoring/` | Prometheus · Alertmanager · Loki · Alloy · Grafana · AI 에이전트 · MCP 서버 · 롤백 실행 서버 compose | `~/snip-monitoring` (rsync 후 `docker compose up -d`) | [monitoring/README.md](monitoring/README.md) |
| `ops/monitoring/agent/` | AI 분석 에이전트 `snip-ops-agent` (#29, #30) | 위 compose 로 빌드 | [agent/README.md](monitoring/agent/README.md) |
| `ops/monitoring/mcp/` | MCP 서버 `snip-ops-mcp`(읽기) · `snip-ops-runner`(롤백) (#28, #30) | 위 compose 로 빌드 | [mcp/README.md](monitoring/mcp/README.md) |
| `ops/monitoring/RUNBOOK.md` | 알림별 의미 · 확인 · 조치 (각 알림의 `runbook_url`) | — | [RUNBOOK.md](monitoring/RUNBOOK.md) |
| `ops/scripts/` | `deployctl.sh` 배포 이력 · 롤백 (#27) | `~/snip-backend` (**Jenkins 가 배포마다 복사**) | [scripts/README.md](scripts/README.md) |
| `ops/scenarios/` | 장애 시나리오 3종과 결과 기록 (#31) | `~/snip-scenarios` (rsync) | [scenarios/README.md](scenarios/README.md) |

`ops/` 는 앱 이미지에 들어가지 않는다(`.dockerignore`). `ops/scripts/deployctl.sh` 외에는 Jenkins 가 배포하지 않으므로, 바꾼 뒤에는 PR 로 레포에 반영하고 서버에 직접 복사한다.

## 실행 방법

| 무엇을 | 어떻게 |
| --- | --- |
| 처음 설치 | [monitoring/README.md](monitoring/README.md) 의 "팀 서버 적용" → "MCP 서버 추가" → "AI 에이전트 추가" → "롤백 승인 추가" 순서 |
| 설정 변경 반영 | [monitoring/README.md](monitoring/README.md) "설정 변경" 표 (Prometheus reload, 컨테이너별 재시작 · 재빌드) |
| 상태 확인 | `docker ps --format '{{.Names}}\t{{.Status}}' \| grep snip` · Grafana **Snip / Snip API (운영)** |
| 도구 직접 호출 (AI 없이) | `docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools get_pod_status` |
| 전체 흐름 시험 | [scenarios/README.md](scenarios/README.md) |

## 알림 규칙

`ops/monitoring/prometheus/rules/`. 모두 운영(`job="snip-api"`)만 본다. 지연 기준은 `loadtest/README.md` 합격 기준과 같다.

| 알림 | 조건 | 심각도 | 보내는 곳 |
| --- | --- | --- | --- |
| `SnipApiDown` | 메트릭 수집 실패 1분 | critical | AI 에이전트 |
| `SnipHigh5xxRate` | 5xx 비율 > 5%, 2분 (분당 3건 이상일 때만) | critical | AI 에이전트 |
| `SnipRedirectLatencyHigh` | `GET /{code}` p95 > 300ms, 5분 | warning | AI 에이전트 |
| `SnipAnalyticsLatencyHigh` | 분석 API p95 > 1s, 5분 | warning | AI 에이전트 |
| `SnipClickRecordFailures` | 클릭 저장 실패 5분 안에 1건 이상, 2분 | warning | AI 에이전트 |
| `SnipOpsAgentUnreachable` | Alertmanager 가 에이전트로 전달 실패 (10분 안) | critical | **Discord webhook 직접** (안전망) |

- `SnipApiDown` 이 울리는 동안 나머지 API 알림은 보내지 않는다 (inhibit).
- Alertmanager 는 같은 이름의 알림을 묶어 보낸다: 첫 알림 30초, 묶음 변화(해결 포함) 1분, 미해결 반복 3시간.
- 에이전트는 같은 알림을 60분 안에 다시 분석하지 않고, 분석은 한 번에 1건만 한다 ([agent/README.md](monitoring/agent/README.md) "처리 규칙").

## 도구 목록

**AI(Claude)가 쓰는 도구** — `snip-ops-mcp`, 모두 읽기 전용, 대상은 `snip-api` · `snip-db` 고정

| 도구 | 하는 일 |
| --- | --- |
| `get_pod_status` | 두 컨테이너의 상태 · 헬스 · 재시작 횟수 · 실행 이미지 태그 · OOM 여부 |
| `search_error_logs` | Loki 로그 검색 (최근 60분 이내, 최대 200줄). 예외 종류 · 경로 · 상태 코드별 요약 |
| `get_deployment_history` | 배포 · 롤백 이력과 지금 실행 중인 태그 |
| `get_service_metrics` | 미리 정한 지표 8종(요청 수 · 5xx 비율 · 경로별 p95 · DB 연결 등)의 요약값 |

**AI 에게 주지 않는 도구** — `snip-ops-runner`

| 도구 | 하는 일 |
| --- | --- |
| `rollback_deployment` | `deployctl.sh rollback` 실행. 실제 실행은 Discord 승인으로 발급된 일회용 토큰(10분)이 있어야 하고, `dry_run` 은 검사만 한다 |

에이전트는 MCP 서버가 늘어나도 위 4종만 Claude 에게 보여 준다(허용 목록). 자세한 입력 제한 · 결과 형식은 [mcp/README.md](monitoring/mcp/README.md).

## 롤백 절차와 제약

**경로 1 — Discord 승인 (기본).** AI 가 롤백을 권장하면 에이전트가 먼저 `dry_run` 으로 검사하고, 통과하면 보고에 [롤백 승인] / [거절] 버튼을 붙인다.
지정 역할을 가진 사람이 10분 안에 승인하면 에이전트가 실행 서버를 직접 호출한다(Claude 를 거치지 않음). 결과와 5분 뒤 에러율 · 컨테이너 상태가 같은 스레드에 올라온다.

**경로 2 — 서버에서 직접.**

```bash
cd ~/snip-backend
./deployctl.sh history                              # 직전 정상 태그 확인
./deployctl.sh rollback prod-<번호> --dry-run         # 검사만
./deployctl.sh rollback prod-<번호> --reason "<사유>"
```

| 제약 | 이유 |
| --- | --- |
| **배포 이력에 있는 태그로만** 되돌린다 | 임의 이미지로 바꾸지 못하게. 이력은 헬스 체크까지 성공한 배포만 기록된다 |
| **DB 리비전이 다르면 거부**한다 (마이그레이션 보호, 종료 코드 3) | 롤백은 코드만 되돌리고 스키마는 되돌리지 않는다. 대상 코드가 지금 스키마와 맞지 않을 수 있다. `alembic downgrade` 는 데이터 손실 위험이 있어 자동으로 하지 않는다 — 사람이 판단한다 |
| 교체 후 `/healthz` 가 실패하면 **원래 이미지로 복귀**한다 | 롤백이 장애를 키우지 않게 |
| 배포와 롤백은 **같은 잠금**을 쓴다 | 동시에 돌지 않게 |
| **다음 Jenkins 배포가 롤백을 덮어쓴다** | Jenkins 는 배포마다 `.env` 를 새로 만든다. 원인 수정이 `main` → `deploy` 로 릴리스될 때까지 `deploy` push 를 멈춘다 |

자세한 내용: [scripts/README.md](scripts/README.md), 알림별 대응: [RUNBOOK.md](monitoring/RUNBOOK.md).

## 보안 요약

| 항목 | 방식 |
| --- | --- |
| 호스트 포트 | Grafana(3000) 외에는 열지 않는다. 컨테이너끼리 Docker 네트워크로만 통신 |
| 서비스 간 인증 | Alertmanager → 에이전트, 에이전트 → MCP · 실행 서버 모두 Bearer 토큰 (`~/snip-monitoring/secrets/`, 커밋하지 않음) |
| Docker 권한 | 읽기 서버는 docker-socket-proxy 로 조회만. 쓰기(docker.sock)는 롤백 실행 서버만, 에이전트와 둘만 있는 내부 네트워크 |
| 롤백 승인 | HMAC 서명 · 10분 만료 · 한 번만 쓰는 토큰. 승인자 · 시각 · 태그를 감사 로그에 기록 |
| Claude API 키 | 에이전트: `~/snip-monitoring/agent.env`(600, Grafana 가 읽는 `.env` 와 분리). CI 실패 분석(#36): Jenkins Credentials |
| AI 로 전송되는 내용 | 로그 메시지(요청 경로 · 단축 코드 · 예외 메시지 포함), 지표 요약, 배포 이력. 방문자 IP 는 앱이 원래 남기지 않는다 |

공용 서버에서는 Docker 권한이 있는 사용자가 컨테이너 환경변수 · 마운트 파일을 볼 수 있다. Claude 키는 용도별로 나누고 workspace 지출 한도를 걸어 둔다.
