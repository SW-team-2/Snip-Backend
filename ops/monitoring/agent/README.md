# snip-ops-agent — AI 장애 1차 분석 에이전트 (#29)

Alertmanager 알림을 받아 **Claude 가 #28 MCP 도구로 원인을 조사**하고, 결과를 **Discord 봇으로 보고**한다.
AI 는 원인 추정과 조치 **제안**만 한다. 롤백은 사람이 Discord 에서 승인한 뒤에만 실행된다(#30, [아래](#롤백-승인-30)).

```
Prometheus 알림 ─▶ snip-alertmanager ──Bearer 토큰──▶ snip-ops-agent  POST /alerts
                                                        │ 202 즉시 응답, 분석은 백그라운드
                                                        ├──Bearer 토큰──▶ snip-ops-mcp (읽기 전용 도구 4종)
                                                        ├──────────────▶ Claude API (claude-sonnet-5-5)
                                                        └──봇 토큰─────▶ Discord 채널 (Embed 보고)

에이전트로 전달 실패 ─▶ SnipOpsAgentUnreachable ─▶ snip-alertmanager ─▶ Discord webhook (안전망)
```

## 처리 규칙

Alertmanager 는 같은 이름(`alertname`)의 알림을 묶어서 보낸다. 묶음 하나를 다음처럼 나눈다.

| 들어온 알림 | 처리 | Discord |
| --- | --- | --- |
| firing, 처음 보거나 쿨다운(기본 60분)이 지남 | **분석** (묶음당 1번) | 🚨 분석 보고 / ⚠️ 자동 분석 실패 |
| firing, 쿨다운 안에 다시 옴 (Alertmanager 재전송 등) | 건너뜀 | 없음 |
| firing, 다른 분석이 진행 중 | 분석하지 않음 (대기열 없음) | ⏳ 분석하지 않았음 |
| resolved | 분석하지 않음, 기록을 지워 재발 시 다시 분석 | ✅ 해결됨 |

- 분석은 한 번에 1건만 한다. 상태(쿨다운 기록)는 메모리에만 두므로 재시작하면 지워진다.
- 연결 테스트용 알림(예: `SnipTestAlert`)도 분석되므로 Claude 비용이 든다.

## Discord 메시지 형식 (`snip_ops_agent/reports.py`)

에이전트 보고 4종과 Alertmanager 안전망 메시지(`alertmanager.yml` 의 `discord` 템플릿)는 같은 틀을 쓴다.

```
🔴 운영 API 오류(5xx) 비율이 12.4%로 기준 5%를 넘었습니다        ← 이모지 + 알림 규칙의 summary (한국어 한 문장)
원인 prod-31 배포(14:02) 이후 POST /api/links 에서 KeyError 가 급증했습니다.
영향 링크 생성 요청의 약 12% 실패, 리다이렉트 · 통계는 정상
근거        • prod-31 배포(05:02Z) 3분 뒤부터 5xx 시작 (get_deployment_history)   ← 최대 4줄, 끝에 출처 도구
권장 조치    🔁 롤백 권장 → `prod-30` / ✅ 사전 검사 통과 …
조사한 도구  `get_deployment_history` → `search_error_logs` → `get_service_metrics` (3회)
신뢰도 · 알림(`SnipHigh5xxRate` · critical) · 시작(KST) · 📊 Grafana            ← 모든 메시지 공통
AI 분석 · 조치는 사람이 결정 · 모델 · 토큰
[ 롤백 승인 ] [ 거절 ]                                                       ← 조건을 만족할 때만 (#30)
```

| 종류 | 제목 | 설명 |
| --- | --- | --- |
| 분석 | 🔴 critical / 🟠 warning + summary | 원인 · 영향 |
| 분석 실패 | ⚠️ + summary | 자동 분석 실패와 이유 |
| 건너뜀 | ⏳ + summary | 다른 분석이 진행 중 |
| 해결됨 | ✅ 해결됨 · 규칙의 `title` (짧은 이름) | 처음 알림 문장. 공통 정보에 종료 시각이 붙는다 |

제목 문장은 알림 규칙(`prometheus/rules/*.yml`)의 `summary`, 해결됨 제목은 `title` 주석에서 온다. 새 규칙을 만들면 두 주석을 함께 적는다.

## 분석 (`snip_ops_agent/analysis.py`)

- `claude-sonnet-5-5`, adaptive thinking, effort `medium`. 결론은 JSON 으로 받는다:
  원인 추정 · 근거 · 영향 범위 · 권장 조치(`none` / `observe` / `rollback`) · 롤백 태그 · 신뢰도.
- 도구 호출은 최대 **15회**. 한도에 닿으면 도구 없이 한 번 더 불러 지금까지 모은 정보로 결론을 내게 한다.
- 전체 시간 제한 **180초**(`ANALYSIS_TIMEOUT_SECONDS`). 넘기면 "자동 분석 실패" 로 보고한다.
- 안전 분류기가 거절하면 서버가 다른 모델로 자동 재시도한다(`fallbacks: "default"`, 베타). 그래도 거절되면 실패로 보고.
- 시스템 프롬프트와 도구 목록은 고정해 두고 프롬프트 캐싱을 쓴다.
- **조회 환경은 경보 라벨로 정한다 (#125).** 경보의 `namespace` 라벨(없으면 `snip-prod`)을 모든 도구 호출의 `namespace` 인자로 넣는다.
  Claude 에게는 이 인자를 보여 주지 않고, Claude 가 넣어도 버린다. 한 묶음에 서로 다른 값이 섞이면 운영으로 조회한다.
  실험 경보 보고는 하단에 `조회 환경 snip-chaos`, 섞였으면 `namespace 섞임 → snip-prod 기준 조회` 가 붙는다.
  프롬프트: 실험 환경 경보도 운영과 같은 기준으로 원인 · 근거 · 권장 조치를 낸다 (실험이라는 이유로 판단을 미루지 않는다).
- 분석마다 Claude 호출 수와 토큰 사용량을 로그에 남긴다(`analysis usage: {...}`). 보고서 하단에도 표시한다.

## 안전장치

| 장치 | 내용 |
| --- | --- |
| 허용 도구 | Claude 에게는 읽기 전용 도구 4종만 보여 준다 (`mcp_tools.ALLOWED_TOOLS`). 롤백 도구는 다른 서버(`snip-ops-runner`)에 있고 Claude 와 연결되지 않는다 |
| 롤백 태그 검증 | 권장 롤백 태그가 `get_deployment_history` 결과에 없으면 지우고 보고서에 "확인되지 않아 제외" 로 표시한다 |
| 멘션 차단 | Discord 메시지의 모든 멘션을 끈다. AI 답변이나 인용한 로그에 `@everyone` 이 있어도 알림이 가지 않는다 |
| 인증 | `POST /alerts` 는 `Authorization: Bearer <secrets/ops_agent_token>` 이 필요하다. 호스트 포트는 열지 않는다 |
| 비밀값 분리 | API 키 · 봇 토큰은 `agent.env` 에만 둔다 (`.env` 는 Grafana 가 읽음) |
| 실패도 보고 | 분석 실패 · 내부 오류도 Discord 에 보고한다. Discord 전송이 실패해도 에이전트는 멈추지 않는다(429 · 5xx 는 1번 재시도) |

**AI 로 전송되는 내용**: 알림 내용과 MCP 도구 결과(로그 메시지 · 예외 · 지표 · 배포 이력)가 Claude API 로 전송된다.

## 설정

| 이름 | 위치 | 설명 |
| --- | --- | --- |
| `ANTHROPIC_API_KEY` | `agent.env` | Claude API 키 |
| `DISCORD_BOT_TOKEN` | `agent.env` | Discord **봇** 토큰 (webhook URL 아님) |
| `DISCORD_CHANNEL_ID` | `agent.env` | 보고 채널 ID |
| `GRAFANA_URL` | `agent.env` (선택) | 보고서의 Grafana 링크 |
| `ALERT_COOLDOWN_MINUTES` | `agent.env` (선택) | 기본 60 |
| `ANALYSIS_TIMEOUT_SECONDS` | `agent.env` (선택) | 기본 180 |
| `secrets/ops_agent_token` | 비밀 파일 | Alertmanager → 에이전트 인증 (32자 이상) |
| `secrets/ops_mcp_token` | 비밀 파일 | 에이전트 → MCP 서버 인증 (#28 과 같은 파일) |
| `MCP_URL` | compose | 기본 `http://snip-ops-mcp:8000/mcp` |
| `DISCORD_APPROVER_ROLE_ID` | `agent.env` (선택) | 롤백 승인 역할 ID. **있을 때만 승인 기능이 켜진다** (#30) |
| `secrets/ops_runner_token` | 비밀 파일 | 에이전트 → 롤백 실행 서버 인증 (#30, 실행 서버와 같은 파일) |
| `secrets/ops_rollback_secret` | 비밀 파일 | 승인 토큰 서명 키 (#30, 실행 서버와 같은 파일, 위 토큰과 다른 값) |
| `RUNNER_URL` · `AUDIT_LOG_FILE` | compose | 기본 `http://snip-ops-runner:8000/mcp` · `/data/rollback-audit.jsonl` |

양식은 [`agent.env.example`](agent.env.example). 값이 빠지면 빠진 항목을 모두 로그에 남기고 시작하지 않는다.
서버 적용 절차는 [`../README.md`](../README.md#ai-에이전트-추가-29-mcp-서버를-적용한-서버에서-1회).

## 롤백 승인 (#30)

AI 가 `rollback` 을 권장하면 에이전트가 **사람의 승인을 받아** 직접 롤백한다. Claude 는 이 과정에 관여하지 않는다.

```
분석 결과 action=rollback, 태그는 배포 이력에서 확인된 것만 (#29)
  └─ 사전 검사: snip-ops-runner 에 dry_run (deployctl.sh rollback --dry-run, 아무것도 바꾸지 않음)
       ├─ 통과 → 보고에 [롤백 승인] [거절] 버튼 + "롤백 사전 검사: 통과 prod-57 → prod-56"
       └─ 거부 (마이그레이션 보호 · 이력에 없음 · 실행 서버 접속 실패) → 버튼 없이 이유만 표시
[롤백 승인] 클릭 ── 지정 역할? ── 10분 안? ── 아직 처리 안 됨? ──▶ 버튼 닫음 "✅ 승인됨 · 이름"
  └─ 일회용 승인 토큰 발급 (HMAC 서명: 태그 · 승인자 · 만료 10분 · nonce)
  └─ snip-ops-runner rollback_deployment(태그, 토큰) → 토큰 검사 → deployctl.sh rollback --by 승인자
  └─ 보고 메시지의 스레드: 시작 → 결과(헬스 체크 포함) → 5분 뒤 5xx 비율 · 컨테이너 상태
```

| 규칙 | 내용 |
| --- | --- |
| 누가 | `DISCORD_APPROVER_ROLE_ID` 역할이 있는 사람만. 다른 사람이 누르면 본인에게만 보이는 거부 답을 주고 감사 로그에 `denied` 로 남긴다 |
| 언제까지 | 보고 후 **10분**. 지나면 버튼이 "⌛ 승인 시간 만료" 로 닫힌다 (30초마다 확인) |
| 몇 번 | 승인 · 거절 중 **처음 한 번**만 처리한다. 동시에 눌러도 롤백은 1번. 승인 토큰도 실행 서버가 한 번만 받는다(재시작해도 유지) |
| 실행 | 에이전트가 실행 서버를 직접 호출한다. Claude 의 도구 목록에는 없고, Claude 가 토큰을 볼 수도 없다 |
| 결과 | 성공 · 실패(원래 이미지로 복귀) · 거부(마이그레이션 보호 등) · 시간 초과를 스레드에 올린다. 성공이면 5분 뒤 지표를 다시 본다 |
| 재시작 | 대기 중인 승인은 메모리에만 있다. 에이전트가 재시작되면 버튼을 눌러도 "대기 정보 없음" 으로 답한다 → 서버에서 `deployctl.sh` 로 직접 |

**감사 로그** — `snip-ops-agent` 의 `/data/rollback-audit.jsonl`(볼륨 `agent-data`)과 컨테이너 로그(`audit: {...}`)에 JSON 한 줄씩 남긴다.

| event | 언제 | 주요 필드 |
| --- | --- | --- |
| `precheck` | 사전 검사 | `image_tag`, `ok`, `detail` |
| `approved` / `rejected` | 버튼 결정 | `image_tag`, `user_id`, `user_name`, `message_id`, `alert_names`, `ts` |
| `denied` | 권한 없는 클릭 | `user_id`, `user_name`, `message_id` |
| `expired` | 10분 경과 | `image_tag`, `message_id` |
| `executed` | 실행 결과 | `image_tag`, `from_image_tag`, `result`, `exit_code`, `approved_by` |
| `post_check` | 5분 후 상태 | `summary` |

롤백 자체는 `~/snip-backend/deploy-history.jsonl` 에도 `{"type":"rollback", "by": 승인자, "reason": ...}` 로 남는다(#27).

```bash
docker exec snip-ops-agent cat /data/rollback-audit.jsonl | tail -n 20
docker logs snip-ops-runner 2>&1 | grep audit       # 실행 서버 쪽 기록 (토큰 거부 포함)
```

⚠️ 롤백은 다음 `deploy` 배포까지만 유지된다. 스레드의 성공 메시지에도 같은 안내가 붙는다 ([ops/scripts/README.md](../../scripts/README.md)).

## 점검

```bash
docker compose ps ops-agent                     # healthy 인지
docker logs --tail 50 snip-ops-agent            # 설정 오류 · 분석 결과 · 토큰 사용량
docker logs snip-ops-agent 2>&1 | grep 'analysis usage'   # 분석별 토큰 사용량
docker logs snip-ops-agent 2>&1 | grep -E 'gateway|audit'  # 승인 버튼 연결 상태 · 감사 기록
```

## 개발

```bash
cd ops/monitoring/agent
docker run --rm -v "$PWD:/src" -w /src python:3.13-slim sh -c \
  'pip install -q -r requirements-dev.txt && python -m pytest -q'
```

- 테스트는 Claude · MCP · Discord 를 가짜로 바꿔 돌린다. **실제 API 를 호출하지 않으므로 비용이 없다.**
  `tests/test_flow.py` 가 webhook → 분석 → 보고 전체 흐름을 확인한다.
- Windows 에서 직접 돌릴 때는 `PYTHONUTF8=1` 을 켠다.
- 이 테스트는 Jenkins 에서 돌지 않는다 (Jenkins 는 앱 테스트만 실행). 고친 뒤에는 위 명령으로 직접 돌린다.
- 승인 흐름은 `tests/test_approval.py` 가 Discord · 실행 서버를 가짜로 바꿔 확인한다 (실제 롤백 없음).
