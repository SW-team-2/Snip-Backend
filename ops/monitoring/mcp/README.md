# snip-ops-mcp — 장애 분석용 MCP 서버

AI(Claude)가 운영 장애를 조사할 때 쓰는 **읽기 전용 도구 4종**을 [MCP](https://modelcontextprotocol.io) 로 제공한다.
AI 는 도구를 고르기만 하고, 실제 조회는 이 서버가 한다. 대상은 `snip-api`, `snip-db` 두 가지이고,
환경은 `namespace` 인자로 운영(`snip-prod`)과 장애 실험(`snip-chaos`) 중 하나만 고른다 (#125). 그 밖의 namespace 는 거부한다.
`namespace` 는 AI 가 아니라 에이전트(#29)가 경보 라벨로 정해 넣는다.

```
AI 에이전트(#29) ──HTTP + Bearer 토큰──▶ snip-ops-mcp ──▶ snip-docker-proxy ─▶ docker.sock (컨테이너 조회만)
                                           ├──▶ snip-loki        (로그)
                                           ├──▶ snip-prometheus  (지표)
                                           ├──▶ ~/snip-backend/deploy-history.jsonl       (운영 배포 이력, 읽기 전용)
                                           └──▶ ~/snip-backend/chaos-deploy-history.jsonl (실험 배포 이력, 읽기 전용, ops/chaos/set-image.sh 가 씀)
```

## 도구

| 도구 | 입력 | 돌려주는 것 |
| --- | --- | --- |
| `get_pod_status` | 없음 | 두 컨테이너의 상태 · 헬스 · 재시작 횟수 · 시작 시각 · 이미지 태그 · 종료 코드 · OOM 여부 |
| `search_error_logs` | `minutes`(1~60, 기본 15), `level`(error/warning/all), `container`(snip-api/snip-db), `contains`(≤200자), `limit`(1~200, 기본 20) | 최신순 로그. JSON 로그는 필요한 필드만(`msg` 500자, 스택트레이스는 예외 종류별 첫 항목에 끝 800자). 예외 종류 · 경로 · 상태 코드별 건수 요약 |
| `get_deployment_history` | `limit`(1~20, 기본 10) | 최신순 배포 · 롤백 이력(`ops/scripts/deployctl.sh` 형식)과 지금 실행 중인 이미지 태그 |
| `get_service_metrics` | `metric`(아래 8개 중 하나), `minutes`(5~180, 기본 30) | 시리즈별 요약값 `current` · `last_at` · `ended` · `min` · `max` · `avg` (원시 시계열은 주지 않는다). 마지막 점이 질의 끝보다 2 step 넘게 앞선 시리즈(Pod 재시작 등으로 끊김)는 `ended: true`, `current: null` |

모든 도구는 `namespace`(`snip-prod` 기본 / `snip-chaos`)도 받는다. 환경마다 조회하는 곳:

| | `snip-prod` | `snip-chaos` |
| --- | --- | --- |
| Pod (k8s 백엔드) | `/api/v1/namespaces/snip-prod/pods` | `/api/v1/namespaces/snip-chaos/pods` (DB 는 `snip-db-0`) |
| 지표 | `job="snip-api"` | `job="snip-chaos-api"` |
| 로그 | `namespace!="snip-chaos"` (라벨 없는 이전 로그 포함) | `namespace="snip-chaos"` |
| 배포 이력 | `HISTORY_FILE` | `CHAOS_HISTORY_FILE` (없으면 "이력 없음" 안내, 운영 이력을 대신 주지 않는다) |

Docker 백엔드(compose 시절)는 `snip-prod` 만 조회한다.

`metric`: `request_rate`, `status_codes`, `error_rate`, `latency_p95`(경로별), `db_pool`, `unhandled_exceptions`, `click_record_failures`, `up`. PromQL 은 `snip_ops_mcp/server.py` 의 `METRICS` 에 고정되어 있고, AI 가 임의 질의를 실행할 수 없다.

### 설계 원칙
- **읽기 전용 · 대상 고정** — 쓰기 동작은 없다. 롤백 도구는 별도 컨테이너(`snip-ops-runner`, 아래)에 있다.
  조회할 수 있는 namespace 는 코드에 고정된 두 개(`backends.NAMESPACES`)뿐이다.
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
| 배포 이력 | 운영 · 실험 이력 파일 두 개만 읽기 전용으로 마운트한다 (같은 폴더의 `.env` 는 보이지 않는다) |
| 쿠버네티스 권한 | `snip-prod` · `snip-chaos` 의 pods get/list 뿐 (`ops/k8s/ops-access/rbac.yaml`) |
| 실행 사용자 | 컨테이너는 root 가 아닌 `mcp` 사용자로 실행된다 |

남은 위험: 프록시는 `GET /containers/*` 단위로 허용하므로, 이론상 MCP 컨테이너에서 같은 서버의 다른 컨테이너 정보 · 로그 조회 요청을 보낼 수 있다. MCP 코드는 `snip-api`, `snip-db` 만 조회한다.

## 롤백 실행 서버 (`snip-ops-runner`, #30)

같은 패키지의 다른 진입점(`python -m snip_ops_mcp.runner_app`, `Dockerfile.runner`)으로 띄우는 **별도 컨테이너**다.
읽기 서버(`snip-ops-mcp`)는 위 보안 설정 그대로 두고, 쓰기 권한이 필요한 롤백만 여기로 분리했다.

```
snip-ops-agent ──ops-exec(internal)── Bearer 토큰 + 승인 토큰 ──▶ snip-ops-runner
                                                                  └─ deployctl.sh rollback (#27, 셸 없이 argv 로)
                                                                       └─ docker.sock → docker compose up -d --no-deps fastapi-app
```

| 도구 | 입력 | 동작 |
| --- | --- | --- |
| `rollback_deployment` | `image_tag`(태그 형식만), `approval_token`, `dry_run`(기본 false), `reason`(≤200자) | `deployctl.sh rollback <태그> --by <승인자> [--reason] [--dry-run]` 실행 후 `result`(`success` / `dry_run_passed` / `failed` / `rejected` / `rejected_migration` / `timeout`), `exit_code`, `from_image_tag`, 출력 끝 40줄을 돌려준다 |

**승인 토큰** (`snip_ops_mcp/approval.py`) — `v1.<payload>.<HMAC-SHA256>`. 에이전트가 Discord 승인 때 `secrets/ops_rollback_secret` 으로 서명한다.

| 검사 | 실패 시 |
| --- | --- |
| `dry_run=false` 인데 토큰 없음 | 거부 (`deployctl.sh` 를 부르지 않는다) |
| 서명 불일치 · 형식 오류 | 거부 |
| 만료(발급 후 10분) · 유효 기간이 10분 초과 | 거부 |
| 토큰의 태그 ≠ 요청한 태그 | 거부 |
| 이미 쓴 토큰(nonce) | 거부. 사용 기록은 `/data/used-approvals.jsonl`(볼륨 `runner-data`)에 남겨 재시작해도 유지. 기록을 못 쓰면 실행하지 않는다 |

- 승인자(`--by`)는 요청 인자가 아니라 **서명된 토큰에서** 꺼낸다.
- `dry_run=true` 는 아무것도 바꾸지 않으므로 토큰 없이 허용한다 (승인 버튼을 띄우기 전 사전 검사).
- 한 번에 1건만 실행한다. 진행 중이면 거부. `deployctl.sh` 의 잠금 대기는 60초(`ROLLBACK_LOCK_WAIT`)로 줄여 Jenkins 배포 중이면 빨리 실패한다.
- 600초(`ROLLBACK_TIMEOUT_SECONDS`) 안에 끝나지 않으면 `timeout` 을 돌려주되 **프로세스는 죽이지 않는다**(되돌리기 단계가 끊기지 않도록). 끝날 때까지 다음 롤백은 막힌다.
- 시작할 때 `deployctl.sh` 경로 · 실행 권한, 배포 폴더 쓰기 권한, Docker 데몬 접근을 확인하고, 하나라도 안 되면 이유를 모두 남기고 멈춘다.
- 요청 · 거부 · 결과는 `audit: {...}` 로그로 남는다 (`docker logs snip-ops-runner | grep audit`).

| 장치 | 내용 |
| --- | --- |
| 네트워크 | 호스트 포트 없음. `ops-exec`(internal) 네트워크에 에이전트와 둘만 있다. 모니터링 네트워크에도 붙지 않는다 |
| 실행 사용자 | 배포 폴더 소유자 UID/GID(`OPS_RUNNER_UID/GID`) + docker 그룹. root 로 돌지 않고, `.env` · 이력 파일 소유자가 바뀌지 않는다 |
| 컨테이너 | `read_only` 루트 파일시스템, `cap_drop: ALL`, `no-new-privileges` |
| 남은 위험 | docker.sock 은 호스트 root 와 같은 권한이다. 이 컨테이너가 뚫리면 호스트가 뚫린다. 그래서 도구 하나 · 내부 네트워크 · 토큰 2중 확인으로 진입점을 좁혔다 |

## 점검

```bash
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools                          # 도구 목록
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools get_pod_status
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools get_deployment_history
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools search_error_logs '{"minutes": 60, "level": "all", "limit": 5}'
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools get_service_metrics '{"metric": "error_rate"}'
```

롤백 실행 서버는 실제 롤백이 되므로 MCP 로 직접 부르지 않는다. 권한 확인은 사전 검사로 한다:

```bash
docker exec snip-ops-runner sh -c '"$DEPLOYCTL" rollback <태그> --dry-run'
```

## 개발

```bash
cd ops/monitoring/mcp
docker run --rm -v "$PWD:/src" -w /src python:3.13-slim sh -c \
  'pip install -q -r requirements-dev.txt && python -m pytest -q'
```

- MCP Python SDK **2.x** (`mcp==2.3.0`). 1.x 의 `FastMCP` 는 2.x 에서 `MCPServer` 로 바뀌었고, HTTP 클라이언트는 `httpx2` 를 쓴다.
- 테스트는 Docker · Loki · Prometheus 응답을 흉내 내고, 실제 MCP 클라이언트로 도구를 호출한다. 토큰 검사는 서버를 HTTP 로 띄워 확인한다.
- `tests/test_runner.py` 는 `deployctl.sh` 대신 받은 인자를 기록하는 가짜 스크립트로 롤백 도구를 확인한다 (실제 Docker 없음).
- 이 테스트는 Jenkins 에서 돌지 않는다 (Jenkins 는 앱 테스트만 실행). 고친 뒤에는 위 명령으로 직접 돌린다.
