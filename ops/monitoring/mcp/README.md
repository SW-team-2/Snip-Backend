# snip-ops-mcp — 장애 분석용 MCP 서버

AI(Claude)가 운영 장애를 조사할 때 쓰는 **읽기 전용 도구 4종**을 [MCP](https://modelcontextprotocol.io) 로 제공한다.
AI 는 도구를 고르기만 하고, 실제 조회는 이 서버가 한다. 대상은 운영 `snip-api`, `snip-db` 로 고정된다.

```
AI 에이전트(#29) ──HTTP + Bearer 토큰──▶ snip-ops-mcp ──▶ snip-docker-proxy ─▶ docker.sock (컨테이너 조회만)
                                           ├──▶ snip-loki        (로그)
                                           ├──▶ snip-prometheus  (지표)
                                           └──▶ ~/snip-backend/deploy-history.jsonl (읽기 전용 파일 1개)
```

## 도구

| 도구 | 입력 | 돌려주는 것 |
| --- | --- | --- |
| `get_pod_status` | 없음 | 두 컨테이너의 상태 · 헬스 · 재시작 횟수 · 시작 시각 · 이미지 태그 · 종료 코드 · OOM 여부 |
| `search_error_logs` | `minutes`(1~60, 기본 15), `level`(error/warning/all), `container`(snip-api/snip-db), `contains`(≤200자), `limit`(1~200, 기본 20) | 최신순 로그. JSON 로그는 필요한 필드만(`msg` 500자, 스택트레이스는 예외 종류별 첫 항목에 끝 800자). 예외 종류 · 경로 · 상태 코드별 건수 요약 |
| `get_deployment_history` | `limit`(1~20, 기본 10) | 최신순 배포 · 롤백 이력(`ops/scripts/deployctl.sh` 형식)과 지금 실행 중인 이미지 태그 |
| `get_service_metrics` | `metric`(아래 8개 중 하나), `minutes`(5~180, 기본 30) | 시리즈별 요약값 `current` · `min` · `max` · `avg` (원시 시계열은 주지 않는다) |

`metric`: `request_rate`, `status_codes`, `error_rate`, `latency_p95`(경로별), `db_pool`, `unhandled_exceptions`, `click_record_failures`, `up`. PromQL 은 `snip_ops_mcp/server.py` 의 `METRICS` 에 고정되어 있고, AI 가 임의 질의를 실행할 수 없다.

### 설계 원칙
- **읽기 전용 · 대상 고정** — 쓰기 동작은 없다. 롤백 도구는 #30 에서 승인 절차와 함께 따로 만든다.
- **입력 제한** — 기간 · 줄 수 · 지표 이름을 범위와 선택지로 제한한다. 범위를 벗어나면 조회하지 않고 실패로 돌려준다.
- **결과 요약** — 도구 결과는 AI 의 입력 토큰이 된다. 원시 데이터 대신 요약값과 잘라낸 필드를 준다.
- **실패도 결과로** — Loki 가 내려가 있는 등 조회에 실패하면 서버가 죽지 않고 "실패" 결과(`is_error`)를 돌려준다. AI 는 다른 도구로 우회할 수 있다.
- **AI 로 전송되는 내용** — 로그 메시지(요청 경로 · 단축 코드 포함)와 예외 메시지가 Claude API 로 전송된다. IP 는 앱이 원래 남기지 않는다.

## 보안

| 장치 | 내용 |
| --- | --- |
| 네트워크 | 호스트 포트를 열지 않는다. `snip-monitoring` 네트워크 안에서만 접근할 수 있다 |
| Bearer 토큰 | 모든 요청에 `Authorization: Bearer <토큰>` 이 필요하다. 없거나 틀리면 401 |
| docker-socket-proxy | MCP 서버에는 docker.sock 을 주지 않는다. 프록시가 `GET /containers/*` 만 허용하고 쓰기(POST) · 이미지 · 볼륨 · 서버 정보 API 는 403 으로 막는다. 프록시는 내부 전용 네트워크(`ops-internal`)에 있어 MCP 서버 외에는 접근할 수 없다 |
| 배포 이력 | 파일 하나만 읽기 전용으로 마운트한다 (같은 폴더의 `.env` 는 보이지 않는다) |
| 실행 사용자 | 컨테이너는 root 가 아닌 `mcp` 사용자로 실행된다 |

남은 위험: 프록시는 `GET /containers/*` 단위로 허용하므로, 이론상 MCP 컨테이너에서 같은 서버의 다른 컨테이너 정보 · 로그 조회 요청을 보낼 수 있다. MCP 코드는 `snip-api`, `snip-db` 만 조회한다.

## 점검

```bash
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools                          # 도구 목록
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools get_pod_status
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools get_deployment_history
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools search_error_logs '{"minutes": 60, "level": "all", "limit": 5}'
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools get_service_metrics '{"metric": "error_rate"}'
```

## 개발

```bash
cd ops/monitoring/mcp
docker run --rm -v "$PWD:/src" -w /src python:3.13-slim sh -c \
  'pip install -q -r requirements-dev.txt && python -m pytest -q'
```

- MCP Python SDK **2.x** (`mcp==2.3.0`). 1.x 의 `FastMCP` 는 2.x 에서 `MCPServer` 로 바뀌었고, HTTP 클라이언트는 `httpx2` 를 쓴다.
- 테스트는 Docker · Loki · Prometheus 응답을 흉내 내고, 실제 MCP 클라이언트로 도구를 호출한다. 토큰 검사는 서버를 HTTP 로 띄워 확인한다.
- 이 테스트는 Jenkins 에서 돌지 않는다 (Jenkins 는 앱 테스트만 실행). 고친 뒤에는 위 명령으로 직접 돌린다.
