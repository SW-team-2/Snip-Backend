# snip-ops-agent — AI 장애 1차 분석 에이전트 (#29)

Alertmanager 알림을 받아 **Claude 가 #28 MCP 도구로 원인을 조사**하고, 결과를 **Discord 봇으로 보고**한다.
AI 는 원인 추정과 조치 **제안**만 한다. 롤백 실행은 사람이 결정한다(승인 버튼은 #30).

```
Prometheus 알림 ─▶ snip-alertmanager ──Bearer 토큰──▶ snip-ops-agent  POST /alerts
                                                        │ 202 즉시 응답, 분석은 백그라운드
                                                        ├──Bearer 토큰──▶ snip-ops-mcp (읽기 전용 도구 4종)
                                                        ├──────────────▶ Claude API (claude-opus-5-5)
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

## 분석 (`snip_ops_agent/analysis.py`)

- `claude-opus-5-5`, adaptive thinking, effort `high`. 결론은 JSON 으로 받는다:
  원인 추정 · 근거 · 영향 범위 · 권장 조치(`none` / `observe` / `rollback`) · 롤백 태그 · 신뢰도.
- 도구 호출은 최대 **15회**. 한도에 닿으면 도구 없이 한 번 더 불러 지금까지 모은 정보로 결론을 내게 한다.
- 전체 시간 제한 **180초**(`ANALYSIS_TIMEOUT_SECONDS`). 넘기면 "자동 분석 실패" 로 보고한다.
- 안전 분류기가 거절하면 서버가 다른 모델로 자동 재시도한다(`fallbacks: "default"`, 베타). 그래도 거절되면 실패로 보고.
- 시스템 프롬프트와 도구 목록은 고정해 두고 프롬프트 캐싱을 쓴다.
- 분석마다 Claude 호출 수와 토큰 사용량을 로그에 남긴다(`analysis usage: {...}`). 보고서 하단에도 표시한다.

## 안전장치

| 장치 | 내용 |
| --- | --- |
| 허용 도구 | Claude 에게는 읽기 전용 도구 4종만 보여 준다 (`mcp_tools.ALLOWED_TOOLS`). MCP 서버에 다른 도구(예: #30 의 `rollback_deployment`)가 생겨도 보이지 않고, 호출도 거부한다 |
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

양식은 [`agent.env.example`](agent.env.example). 값이 빠지면 빠진 항목을 모두 로그에 남기고 시작하지 않는다.
서버 적용 절차는 [`../README.md`](../README.md#ai-에이전트-추가-29-mcp-서버를-적용한-서버에서-1회).

## 점검

```bash
docker compose ps ops-agent                     # healthy 인지
docker logs --tail 50 snip-ops-agent            # 설정 오류 · 분석 결과 · 토큰 사용량
docker logs snip-ops-agent 2>&1 | grep 'analysis usage'   # 분석별 토큰 사용량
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
- 롤백 승인 버튼과 실행은 #30 에서 추가한다.
