# 운영 모니터링 스택

운영(prod) API 의 메트릭·로그·트레이스를 수집하고, 장애 조건에서 AI 분석 에이전트가 원인을 조사해 Discord 로 보고한다.

| 컨테이너 | 역할 | 접근 |
| --- | --- | --- |
| `snip-prometheus` | snip-prod · snip-dev 의 API Pod 마다 `/metrics` 수집(15초, 쿠버네티스 API 경유, [수평 확장 후](#수평-확장-후-pod-마다-수집)), 알림 규칙 평가, 15일 보존 | 내부 `:9090` |
| `snip-alertmanager` | 알림 묶기·반복 제어 후 AI 에이전트로 전송 (에이전트 전달 실패 알림만 Discord webhook 으로) | 내부 `:9093` |
| `snip-loki` | 로그 저장, 15일 보존 | 내부 `:3100` |
| `snip-alloy` | `snip-api`, `snip-db` 로그만 Loki 로 전송 (Docker 로그 + k8s 는 API 로 모든 노드의 Pod 로그). 앱 트레이스(OTLP)를 받아 Tempo 로 전달 | 내부 `:12345`, 트레이스 수신 `172.17.0.1:4318` (서버 안에서만) |
| `snip-tempo` | 분산 트레이스 저장 (Tempo 3, 7일 보존) | 내부 `:3200` |
| `snip-grafana` | 대시보드 **Snip / Snip API (운영)** | 호스트 `:3000` |
| `snip-ops-mcp` | AI 장애 분석용 MCP 서버 (읽기 전용 도구 4종, Bearer 토큰). [mcp/README.md](mcp/README.md) | 내부 `:8000` |
| `snip-docker-proxy` | MCP 서버의 Docker 조회 전용 프록시 (쓰기 API 차단) | 내부 전용 네트워크 `:2375` |
| `snip-ops-agent` | AI 장애 1차 분석 에이전트. 알림을 받아 Claude 가 MCP 도구로 원인을 조사하고 Discord 봇으로 보고. 롤백 권장이면 [롤백 승인] / [거절] 버튼. [agent/README.md](agent/README.md) | 내부 `:8000` |
| `snip-ops-runner` | 롤백 실행 서버 (#30). Discord 승인 후 에이전트가 직접 호출하는 `rollback_deployment` 하나만 제공. Claude 는 접근 불가. [mcp/README.md](mcp/README.md#롤백-실행-서버-snip-ops-runner-30) | 내부 전용 네트워크 `:8000` |

```
snip-api ──(host :8000)───▶ snip-prometheus ──▶ snip-alertmanager ──▶ snip-ops-agent ──▶ Claude API
   │ 컨테이너 로그                    │                   │                │   └──▶ Discord 봇 (보고)
   ├──▶ snip-alloy ──▶ snip-loki      │                   │                └──▶ snip-ops-mcp ──▶ Loki · Prometheus · Docker/k8s
   └─(트레이스 OTLP)─▶ snip-alloy ──▶ snip-tempo
                                      └──▶ snip-grafana   └─(에이전트 전달 실패 시)─▶ Discord webhook
         (모두 snip-monitoring 네트워크)
```

- 팀 서버는 다른 팀 컨테이너가 함께 도는 **공용 서버**다. 수집 대상은 이름으로 `snip-api`, `snip-db` 만 허용한다 (`alloy/config.alloy`, `prometheus/prometheus.yml`).
- 장애 실험 환경(namespace `snip-chaos`)의 API 는 job `snip-chaos-api`(호스트 `:5005`, 라벨 `namespace="snip-chaos"`)로 따로 수집한다. 기존 운영 규칙(`job="snip-api"`)에는 섞이지 않는다. 실험용 규칙은 `namespace` 라벨이 경보에 남게 쓴다 (`sum by (namespace)` 등). ops-agent 는 `namespace` 가 `snip-prod` 가 아닌 경보에 **롤백 버튼을 붙이지 않는다** (라벨이 없으면 운영으로 본다).
  AI 분석 도구(ops-mcp)는 경보의 `namespace` 환경을 조회한다 (#125, 아래 "실험 환경 조회 추가"). 실험 환경 로그도 Alloy 가 `namespace="snip-chaos"` 라벨로 수집하고, 운영 대시보드는 이를 뺀다.
- prod 가 쿠버네티스(snip-prod)로 옮겨간 뒤에는 ops-mcp·ops-runner 가 k8s API 를 쓴다. 방화벽·권한·전환 스위치는 [ops/k8s/ops-access/README.md](../k8s/ops-access/README.md).
- 데이터소스와 대시보드는 **파일이 원본**이다 (`grafana/provisioning`, `grafana/dashboards`). UI 에서 고친 대시보드는 JSON 으로 내보내 커밋한다.

## 분산 트레이스 (Tempo)

요청 하나가 API · DB 쿼리 · Claude API 호출에서 각각 얼마나 걸렸는지 본다.

```
snip-api Pod (sogang004)        ──OTLP/HTTP──▶ 172.17.0.1:4318    ┐
snip-api Pod (워커 011·013·014·015) ──OTLP/HTTP──▶ 163.239.77.77:4318 ┴▶ snip-alloy ──OTLP/gRPC──▶ snip-tempo:4317 ◀── Grafana
```

- **앱**: `OTEL_EXPORTER_OTLP_ENDPOINT` 가 있을 때만 켜진다 (`app/core/tracing.py`). FastAPI 요청, SQLAlchemy 쿼리, anthropic SDK 호출이 span 이 된다. `/healthz`, `/metrics` 는 남기지 않는다. 트레이스는 들어온 요청에서만 시작하므로, 요청 밖의 쿼리(readinessProbe 의 DB 확인 등)는 남지 않는다.
- **방문자 IP 는 남기지 않는다**: span 의 접속 주소 속성(`net.peer.ip`, `client.address` 등)은 앱에서 내보내기 전에 지운다.
- **요청 ID · 로그 연결**: 서버 span 에 `snip.request_id`(응답 헤더 `X-Request-Id` 값)가 붙고, 요청 중에 남긴 로그 JSON 에는 `trace_id` 가 붙는다.
- **Alloy 수신 포트**는 기본으로 Docker 브리지 주소(`docker0`, `172.17.0.1`)에만 연다. 같은 서버의 Pod 만 닿는다.
  워커 노드에 API Pod 가 뜨면(2026-12 확장 이후) 아래 **"워커 노드의 Pod 에서 보내기"** 로 노드 IP 에도 연다.

### 켜기 (팀 서버, 최초 1회)

```bash
# 1) 레포의 ops/monitoring 을 서버로 복사 (로컬에서. 아래 "팀 서버 적용" 3) 과 같은 명령)
rsync -av --exclude secrets --exclude .env --exclude agent.env ops/monitoring/ <계정>@<팀서버>:~/snip-monitoring/

# 2) Tempo 기동, Alloy · Grafana 다시 만들기 (설정 · 포트 반영)
cd ~/snip-monitoring
docker compose up -d tempo
docker compose up -d --force-recreate alloy grafana
docker compose ps tempo alloy grafana          # 모두 Up

# 3) Pod 에서 Alloy 에 닿는지 확인 (HTTP 응답 코드가 나오면 됨. 시간 초과면 아래 "안 될 때")
kubectl -n snip-prod exec deploy/snip-api -c snip-api -- python -c \
  "import urllib.request as u; print(u.urlopen(u.Request('http://172.17.0.1:4318/v1/traces', data=b'{}', headers={'Content-Type': 'application/json'}), timeout=5).status)"
```

4) Jenkins Credentials 의 `.env`(`snip-backend-env`, `snip-backend-env-dev`)에 한 줄 추가하고 백엔드를 다시 배포한다. Jenkins 가 `DEPLOY_ENV`(prod / dev)를 함께 넣어 환경이 구분된다.

```
OTEL_EXPORTER_OTLP_ENDPOINT=http://172.17.0.1:4318
```

끄려면 그 줄을 지우고 다시 배포한다. 앱은 수집 서버가 죽어도 요청을 기다리지 않는다 (별도 스레드가 모아 보내고, 넘치면 버린다).

### 워커 노드의 Pod 에서 보내기

워커 노드(sogang011 · 013 · 014 · 015)의 Pod 는 sogang004 의 `172.17.0.1` 에 닿지 않는다. 노드 IP(`163.239.77.77`)로 보낸다.
Docker 가 연 포트는 **ufw 를 거치지 않으므로** 그냥 열면 학교망 전체에서 닿는다. 그래서 **방화벽을 먼저** 넣는다.

```bash
# 1) 방화벽: eth0 으로 들어오는 4318 은 쿠버네티스 노드 IP 만 통과 (DOCKER-USER 체인, sudo 를 묻는다)
bash ~/Snip-Backend/ops/monitoring/otlp-firewall.sh
bash ~/Snip-Backend/ops/monitoring/otlp-firewall.sh status     # 노드 수만큼 RETURN + DROP 1줄

# 2) 모든 주소에 열기 (172.17.0.1 도 계속 열려 있어 기존 Pod 는 그대로 보낸다)
cd ~/snip-monitoring
grep -q '^OTLP_BIND_ADDR=' .env 2>/dev/null && sed -i 's/^OTLP_BIND_ADDR=.*/OTLP_BIND_ADDR=0.0.0.0/' .env || echo 'OTLP_BIND_ADDR=0.0.0.0' >> .env
docker compose up -d alloy
docker compose port alloy 4318                                  # 0.0.0.0:4318

# 3) 확인: 워커 노드의 Pod 에서는 닿고(응답 코드), 노드가 아닌 서버(sogang012)에서는 시간 초과
POD=$(kubectl -n snip-dev get pod -l app.kubernetes.io/name=snip-api -o jsonpath='{.items[0].metadata.name}')
kubectl -n snip-dev exec "$POD" -c snip-api -- python -c \
  "import urllib.request as u; print(u.urlopen(u.Request('http://163.239.77.77:4318/v1/traces', data=b'{}', headers={'Content-Type': 'application/json'}), timeout=5).status)"
# sogang012 에서: curl -m 5 -s -o /dev/null -w '%{http_code}\n' http://163.239.77.77:4318/v1/traces   → 000 (막힘)
```

4) Jenkins Credentials 의 `.env` 에서 주소를 바꾸고 다시 배포한다. dev(`snip-backend-env-dev`)부터, prod(`snip-backend-env`)는 prod 를 확장할 때.

```
OTEL_EXPORTER_OTLP_ENDPOINT=http://163.239.77.77:4318
```

- **재부팅하면 방화벽 규칙이 사라진다.** 서버를 다시 켠 뒤 `otlp-firewall.sh status` 로 확인하고 없으면 1) 을 다시 실행한다.
  규칙 없이 `0.0.0.0` 으로 열려 있으면 학교망에서 4318 에 닿는다 (트레이스를 넣을 수만 있고 읽을 수는 없다).
- 노드를 더하거나 빼면 1) 을 다시 실행한다 (노드 IP 를 `kubectl get nodes` 에서 읽는다).
- 되돌리기: `otlp-firewall.sh remove` → `.env` 의 `OTLP_BIND_ADDR` 줄 삭제 → `docker compose up -d alloy`.

### Grafana 에서 보기

**대시보드 Snip / Snip API (운영)**에서 **경로별 응답 시간 (p50 / p95)** 바로 아래 **트레이스 (Tempo, 운영)** 구역. 지표로 언제 · 어느 API 가 느린지 보고, 바로 아래에서 그 요청의 원인 구간을 연다:

| 패널 | 내용 |
| --- | --- |
| 느린 요청 (100ms 초과) | 운영 API 요청 중 100ms 를 넘긴 것 (최근 20건) |
| 서버 오류 (5xx) | 운영 API 요청 중 5xx 로 끝난 것 (최근 20건) |
| 최근 요청 | 운영 API 의 최근 요청 20건. 트레이스가 잘 쌓이고 있는지 여기서 본다 |
| 요청 ID 로 찾기 | **맨 아래 접힌 구역**(사용자 문의 대응). 펼친 뒤 맨 위 **요청 ID** 칸에 `X-Request-Id`(로그의 `request_id`) 값을 넣으면 그 요청 |
| 선택한 트레이스 | 위 표에서 **Trace ID 를 누르면** 그 요청이 API · DB · Claude API 에서 쓴 시간을 막대(워터폴)로. 맨 위 **Trace ID** 칸에 직접 넣어도 된다 |

- **Explore → 데이터소스 Tempo → Search**: Service Name `snip-api`, 환경은 `deployment.environment.name`, 느린 요청은 Duration 으로 거른다. TraceQL 예: `{ resource.deployment.environment.name = "prod" && duration > 100ms }`
- **요청 ID 로 찾기**: `{ span.snip.request_id = "<X-Request-Id 값>" }`
- **로그 → 트레이스**: Explore → Loki 에서 snip-api 로그 줄을 펼치면 `TraceID` 옆 **Tempo 에서 보기** 링크
- **트레이스 → 로그**: 트레이스의 span 에서 **Logs for this span** (같은 `trace_id` 의 snip-api 로그)

### 안 될 때

| 증상 | 확인 |
| --- | --- |
| 3) 이 시간 초과 | `docker compose port alloy 4318` 이 `172.17.0.1:4318`(또는 `0.0.0.0:4318`)인지, `ip -4 addr show docker0` 주소가 172.17.0.1 인지 |
| 워커 노드 Pod 에서만 시간 초과 | `otlp-firewall.sh status` 에 그 노드 IP 가 있는지, `OTLP_BIND_ADDR=0.0.0.0` 으로 alloy 를 다시 만들었는지 |
| 트레이스가 없다 | API 로그에 `트레이스 수집 켜짐` 이 있는지 (`kubectl -n snip-prod logs deploy/snip-api -c snip-api \| grep 트레이스`), `docker logs snip-alloy` 에 export 오류가 있는지 |
| Grafana 에 Tempo 가 없다 | `grafana` 를 `--force-recreate` 로 다시 만들었는지 (데이터소스는 시작할 때 읽는다) |

## 알림 규칙 (`prometheus/rules/snip-api.yml`)

| 알림 | 조건 | 심각도 |
| --- | --- | --- |
| `SnipApiDown` | 메트릭 수집 실패 1분 | critical |
| `SnipHigh5xxRate` | 5xx 비율 > 5% 2분 (초당 0.05건 이상일 때만) | critical |
| `SnipRedirectLatencyHigh` | `GET /{code}` p95 > 300ms 5분 | warning |
| `SnipAnalyticsLatencyHigh` | 분석 API p95 > 1s 5분 | warning |
| `SnipClickRecordFailures` | 클릭 저장 실패가 5분 안에 1건 이상, 2분 지속 | warning |
| `SnipOpsAgentUnreachable` (`rules/ops-agent.yml`) | Alertmanager → AI 에이전트 전달 실패가 10분 안에 1건 이상. **Discord webhook 으로 직접** 보낸다 | critical |

지연 기준은 `loadtest/README.md` 의 합격 기준과 같다. 알림별 확인·조치 순서는 [RUNBOOK.md](RUNBOOK.md) 에 있다. `SnipApiDown` 이 울리는 동안에는 나머지 알림을 보내지 않는다.

## 팀 서버 적용 (최초 1회, 기존 Grafana 이전)

기존 Grafana(compose 프로젝트 `grafana`, 볼륨 `grafana_grafana-data`)를 이 compose 로 옮긴다. **데이터 볼륨은 그대로 이어 쓰므로 사용자·설정이 유지된다.**

```bash
# 0) 실행 중인 Grafana 버전이 docker-compose.yml 의 태그(13.0.2)와 같은지 확인한다
docker exec snip-grafana grafana server -v

# 1) 기존 설정 백업
cp -a ~/snip-monitoring ~/snip-monitoring.bak-$(date +%Y%m%d)

# 2) 기존 Grafana 중지 (-v 를 붙이지 않는다. 붙이면 데이터 볼륨이 지워진다)
docker compose -p grafana down

# 3) 레포의 ops/monitoring 을 서버로 복사 (로컬에서 실행)
rsync -av --exclude secrets --exclude .env --exclude agent.env ops/monitoring/ <계정>@<팀서버>:~/snip-monitoring/

# 4) 비밀값 생성 (서버에서). Alertmanager 는 nobody 사용자로 실행되므로 파일은 644, 폴더는 700 으로 막는다
mkdir -p ~/snip-monitoring/secrets && chmod 700 ~/snip-monitoring/secrets
printf '%s' '<Discord webhook URL>' > ~/snip-monitoring/secrets/discord_webhook_url
chmod 644 ~/snip-monitoring/secrets/discord_webhook_url
# 기존 Grafana 에 환경변수(GF_*)를 썼다면 ~/snip-monitoring/.env 로 옮긴다

# 5) 기동
cd ~/snip-monitoring && docker compose up -d
```

> `secrets/discord_webhook_url` 이 없으면 Docker 가 같은 이름의 **빈 폴더**를 만들고 Alertmanager 가 시작하지 못한다. 4) 를 먼저 한다.
>
> compose 에는 MCP 서버(#28)와 AI 에이전트(#29)도 있다. 처음 적용하는 서버라면 5) 전에 아래 두 절의 비밀값(`secrets/ops_mcp_token`, `secrets/ops_agent_token`)과 배포 이력 파일도 만든다. `secrets/ops_agent_token` 이 없으면 Alertmanager 가 시작을 거부한다.

## MCP 서버 추가 (#28, 위 적용을 마친 서버에서 1회)

```bash
cd ~/snip-monitoring

# 1) 배포 이력 파일이 있어야 한다 (ops/scripts/deployctl.sh 가 만든다).
#    없으면 compose 가 시작을 거부한다 (빈 폴더가 생기는 것을 막기 위해 create_host_path: false).
ls -l ~/snip-backend/deploy-history.jsonl

# 2) MCP 토큰 만들기 (32자 이상). AI 에이전트(#29)도 같은 파일을 쓴다. 채팅·레포에 붙이지 않는다.
python3 -c "import secrets; print(secrets.token_hex(32))" > secrets/ops_mcp_token
chmod 644 secrets/ops_mcp_token          # 컨테이너의 mcp 사용자가 읽는다. secrets/ 폴더는 700

# 3) 레포의 ops/monitoring 을 다시 복사한 뒤 (mcp/ 폴더 포함) 빌드·기동
docker compose up -d --build docker-proxy ops-mcp

# 4) 확인
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools get_pod_status
```

## AI 에이전트 추가 (#29, MCP 서버를 적용한 서버에서 1회)

적용하면 **알림이 Discord webhook 대신 에이전트로 간다.** 에이전트가 원인을 분석해 Discord **봇**으로 보고하고,
에이전트로 전달하지 못할 때만 `SnipOpsAgentUnreachable` 이 기존 Discord webhook 으로 간다.

```bash
cd ~/snip-monitoring

# 1) Discord 봇 준비 (Discord 에서, 1회)
#    Developer Portal → New Application → Bot → Reset Token 으로 봇 토큰 발급
#    OAuth2 → URL Generator: scope bot, 권한 View Channel · Send Messages · Embed Links
#    (#30 대비 Create Public Threads · Send Messages in Threads 도) → 생성된 URL 로 서버에 초대
#    개발자 모드 → 보고 채널(#monitoring) 우클릭 → 채널 ID 복사
#    기존 Snip-bot 은 webhook 이라 봇 토큰으로 쓸 수 없다.

# 2) 알림 수신 토큰 (32자 이상). Alertmanager(nobody)와 에이전트가 읽으므로 644. 채팅·레포에 붙이지 않는다.
python3 -c "import secrets; print(secrets.token_hex(32))" > secrets/ops_agent_token
chmod 644 secrets/ops_agent_token

# 3) agent.env 작성 (양식: agent/agent.env.example). .env 에 넣지 않는다 (Grafana 가 읽음)
cp agent/agent.env.example agent.env && chmod 600 agent.env && vi agent.env

# 4) 레포의 ops/monitoring 을 다시 복사한 뒤 (agent/ 포함, agent.env 는 --exclude) 설정 검증
docker run --rm -v "$PWD/alertmanager/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro" -v "$PWD/secrets:/etc/alertmanager/secrets:ro" \
  --entrypoint amtool prom/alertmanager:v0.28.1 check-config /etc/alertmanager/alertmanager.yml
docker run --rm -v "$PWD/prometheus:/etc/prometheus:ro" --entrypoint promtool prom/prometheus:v3.5.0 \
  check config /etc/prometheus/prometheus.yml

# 5) 에이전트 기동 → healthy 확인 → Alertmanager · Prometheus 에 반영
docker compose up -d --build ops-agent
docker compose ps ops-agent
docker compose up -d alertmanager           # 새 토큰 파일 마운트 때문에 restart 가 아니라 up 으로 다시 만든다
docker exec snip-prometheus wget -qO- --post-data='' localhost:9090/-/reload

# 6) 끝까지 확인: 테스트 알림 → Discord 에 🚨 보고(분석 1건, Claude 비용 발생) → 약 5분 뒤 ✅ 해결됨
#    --start 를 빼면 Alertmanager 가 시작 시각을 --end 와 같게 기록한다. 공백이 있는 값은 큰따옴표째 넘긴다.
docker exec snip-alertmanager amtool alert add SnipTestAlert severity=warning \
  --annotation='summary="AI 에이전트 연결 테스트"' \
  --start="$(date -u +%Y-%m-%dT%H:%M:%SZ)" --end="$(date -u -d '+5 min' +%Y-%m-%dT%H:%M:%SZ)" \
  --alertmanager.url=http://localhost:9093
docker logs -f snip-ops-agent                # alerts received → analysis done → discord report sent
```

> 에이전트를 멈추고(`docker compose stop ops-agent`) 테스트 알림을 보내면 약 10분 안에 `SnipOpsAgentUnreachable` 이 기존 Discord webhook 으로 와야 한다 (안전망 확인).

## 롤백 승인 추가 (#30, AI 에이전트를 적용한 서버에서 1회)

적용하면 AI 가 롤백을 권장한 보고에 **[롤백 승인] / [거절] 버튼**이 붙는다. 지정한 Discord 역할을 가진 사람이 승인해야만
`snip-ops-runner` 가 `~/snip-backend/deployctl.sh rollback` 을 실행한다. 흐름은 [agent/README.md](agent/README.md#롤백-승인-30) 참고.

```bash
cd ~/snip-monitoring

# 1) Discord 준비 (Discord 에서, 1회)
#    봇 권한에 Create Public Threads · Send Messages in Threads 가 있는지 확인 (#29 에서 넣었으면 그대로)
#    승인 역할(예: @snip-oncall)을 만들고 승인할 사람에게 준다 → 서버 설정 → 역할 우클릭 → 역할 ID 복사
#    (Discord 서버의 모든 멤버에게 허용하려면 역할 대신 서버 ID를 넣는다: 서버 아이콘 우클릭 → 서버 ID 복사. @everyone 역할 ID = 서버 ID)
#    특권 인텐트(Message Content · Server Members)는 켜지 않아도 된다

# 2) 비밀값 2개 (32자 이상, 서로 다른 값). 에이전트(uid 10003)와 실행 서버가 읽으므로 644. 채팅·레포에 붙이지 않는다.
python3 -c "import secrets; print(secrets.token_hex(32))" > secrets/ops_runner_token     # 에이전트 → 실행 서버 인증
python3 -c "import secrets; print(secrets.token_hex(32))" > secrets/ops_rollback_secret  # 승인 토큰 서명 키 (전송되지 않음)
chmod 644 secrets/ops_runner_token secrets/ops_rollback_secret

# 3) 실행 서버가 쓸 경로 · 사용자를 .env 에 추가 (비밀값 아님). 배포 폴더 소유자로 실행해야
#    deployctl.sh 가 고치는 .env · deploy-history.jsonl 의 소유자가 바뀌지 않아 다음 Jenkins 배포가 깨지지 않는다.
cat >> .env <<EOF
SNIP_DEPLOY_DIR=$(cd ~/snip-backend && pwd)
OPS_RUNNER_UID=$(stat -c %u ~/snip-backend)
OPS_RUNNER_GID=$(stat -c %g ~/snip-backend)
DOCKER_GID=$(stat -c %g /var/run/docker.sock)
EOF

# 4) agent.env 에 승인 역할 ID 추가
echo 'DISCORD_APPROVER_ROLE_ID=<역할 ID>' >> agent.env

# 5) 레포의 ops/monitoring 을 다시 복사한 뒤 (mcp/Dockerfile.runner 포함) 실행 서버 → 에이전트 순으로 기동
docker compose up -d --build ops-runner
docker logs snip-ops-runner                  # "rollback runner ready" 가 보여야 한다 (아니면 설정 오류 목록이 나온다)
docker compose up -d --build ops-agent
docker exec snip-ops-agent python -c "import urllib.request; print(urllib.request.urlopen('http://localhost:8000/healthz').read())"
#   → "approval_gateway":"connected"

# 6) 실행 서버 권한 확인 (아무것도 바꾸지 않는 사전 검사). 이력에서 직전 deploy 태그를 골라 dry-run 한다.
#    잠금 파일 · docker compose · DB 리비전 조회가 실행 서버 사용자로 되는지 확인된다.
docker exec snip-ops-runner sh -c '"$DEPLOYCTL" history 3'
docker exec snip-ops-runner sh -c '"$DEPLOYCTL" rollback <직전 태그> --dry-run'   # "검사를 모두 통과했습니다"
ls -l ~/snip-backend/.env ~/snip-backend/.deploy.lock                           # 소유자가 그대로인지
```

> 끝까지 확인(실제 롤백 승인)은 운영을 바꾸므로 #31 시나리오에서 팀 공지 후 진행한다.
>
> `docker.sock` 은 호스트 root 와 같은 권한이다. 실행 서버는 호스트 포트 없이 에이전트만 있는 내부 네트워크(`ops-exec`)에 두고,
> Bearer 토큰과 서명된 일회용 승인 토큰을 모두 확인한 뒤에만 `deployctl.sh` 를 (셸 없이) 실행한다.

## 실험 환경 조회 추가 (#125, AI 에이전트를 적용한 서버에서 1회)

적용하면 snip-chaos 경보의 AI 분석이 **실험 환경**의 Pod · 로그 · 지표 · 배포 이력을 조회한다 (전에는 운영만 조회).
운영 경보 분석은 그대로다. 실험 환경(namespace `snip-chaos`)이 있어야 한다 (`ops/k8s/app/overlays/chaos`).

```bash
# 1) 권한: ops-mcp · Alloy 에 snip-chaos 읽기 권한 (토큰은 그대로, make-credentials.sh 다시 실행할 필요 없음)
kubectl apply -f ~/Snip-Backend/ops/k8s/ops-access/rbac.yaml
kubectl auth can-i list pods -n snip-chaos --as=system:serviceaccount:snip-prod:snip-ops-mcp          # yes
kubectl auth can-i get pods/log -n snip-chaos --as=system:serviceaccount:snip-prod:snip-alloy         # yes
kubectl auth can-i patch deployments -n snip-chaos --as=system:serviceaccount:snip-prod:snip-ops-mcp  # no

# 2) 실험용 배포 이력 파일 (없으면 compose 가 ops-mcp 시작을 거부한다)
touch ~/snip-backend/chaos-deploy-history.jsonl

# 3) 레포의 ops/monitoring 을 다시 복사 (위 "팀 서버 적용" 3)), ops/chaos 도 ~/snip-ops/chaos 로 (set-image.sh)

# 4) 설정 검증 후 반영 (대시보드 JSON 은 30초 안에 자동 반영)
cd ~/snip-monitoring
docker run --rm -v "$PWD/alloy:/etc/alloy:ro" grafana/alloy:v1.10.0 fmt /etc/alloy/config.alloy
docker compose up -d --build ops-mcp ops-runner ops-agent
docker compose restart alloy        # 설정 파일만 바뀌어 up 으로는 다시 만들지 않는다
sleep 30; docker logs --since 1m snip-alloy 2>&1 | grep -iE 'level=(error|warn)'   # forbidden 이면 1) 확인
#    재시작 직후 'context canceled', snip-db 'timestamp too old' 는 1회성이라 무시

# 5) 확인
docker exec snip-ops-mcp python -m snip_ops_mcp.try_tools get_pod_status '{"namespace": "snip-chaos"}'
docker exec snip-grafana wget -qO- http://snip-loki:3100/loki/api/v1/label/namespace/values   # snip-chaos 가 보여야 함
#    실험 경보 1회 (Claude 비용 발생) → Discord 보고 근거가 snip-chaos 값인지, 하단에 "조회 환경 snip-chaos" 가 있는지
docker exec snip-alertmanager amtool alert add SnipChaosTestAlert severity=warning namespace=snip-chaos \
  --annotation='summary="실험 환경 조회 테스트 (#125)"' \
  --start="$(date -u +%Y-%m-%dT%H:%M:%SZ)" --end="$(date -u -d '+5 min' +%Y-%m-%dT%H:%M:%SZ)" \
  --alertmanager.url=http://localhost:9093
#    운영 분석이 그대로인지: 위 "AI 에이전트 추가" 6) 의 SnipTestAlert 1회 (하단에 조회 환경 표시가 없어야 함)
```

- 실험 이미지는 `ops/chaos/set-image.sh` 로 바꿔야 배포 이력이 남는다 (`ops/chaos/README.md`).
- 에이전트와 MCP 서버는 어느 쪽을 먼저 올려도 된다. 에이전트는 서버 도구에 `namespace` 가 있을 때만 넣고, 서버는 인자가 없으면 운영을 조회한다.

## 확인

```bash
# 수집 대상이 up 인지
docker exec snip-prometheus wget -qO- localhost:9090/api/v1/targets | grep -o '"health":"[a-z]*"'
# 로그가 들어오는지 (snip-api, snip-db 가 보여야 함)
docker exec snip-grafana wget -qO- http://snip-loki:3100/loki/api/v1/label/container/values
# Alloy 오류 (docker.sock 권한 문제 등)
docker logs snip-alloy 2>&1 | grep -iE 'level=(error|warn)'
```

Grafana(`http://<팀서버>:3000`) → Dashboards → **Snip / Snip API (운영)**.

## 설정 변경

| 변경 | 반영 |
| --- | --- |
| Prometheus 설정·규칙 | `docker exec snip-prometheus wget -qO- --post-data='' localhost:9090/-/reload` |
| Alertmanager | `docker compose restart alertmanager` |
| Alloy · Loki | `docker compose restart alloy` / `loki` |
| MCP 서버 코드 (`mcp/`) | `docker compose up -d --build ops-mcp ops-runner` (두 서버가 같은 코드를 쓴다) |
| AI 에이전트 코드 (`agent/`) · `agent.env` | `docker compose up -d --build ops-agent` |
| Grafana 대시보드 JSON | 30초 내 자동 반영 |

변경 전 검증:

```bash
docker run --rm -v "$PWD/prometheus:/etc/prometheus:ro" --entrypoint promtool prom/prometheus:v3.5.0 check config /etc/prometheus/prometheus.yml
docker run --rm -v "$PWD/loki/loki.yml:/etc/loki/loki.yml:ro" grafana/loki:3.5.3 -config.file=/etc/loki/loki.yml -verify-config
docker run --rm -v "$PWD/alloy:/etc/alloy:ro" grafana/alloy:v1.10.0 fmt /etc/alloy/config.alloy
docker run --rm -v "$PWD/alertmanager/alertmanager.yml:/etc/alertmanager/alertmanager.yml:ro" -v "$PWD/secrets:/etc/alertmanager/secrets:ro" --entrypoint amtool prom/alertmanager:v0.28.1 check-config /etc/alertmanager/alertmanager.yml
```

## 로그 검색 (Grafana Explore → Loki)

`snip-api` 로그는 JSON 이고 `level` 만 라벨이다. 나머지 필드는 `| json` 으로 꺼내 거른다.

```logql
{container="snip-api", level="error"}                                   # 에러 로그
{container="snip-api"} | json | logger="snip.access" | status >= 500    # 5xx 요청
{container="snip-api"} | json | route="/{code}" | duration_ms > 300     # 느린 리다이렉트
{container="snip-api"} |= "<X-Request-Id 값>"                            # 요청 하나 추적
{container="snip-api", namespace="snip-chaos"}                          # 장애 실험 환경 로그 (#125)
```

쿠버네티스 로그에는 `namespace` 라벨이 붙는다. 실험 환경 로그는 `env="chaos"` 이고, 운영만 보려면 `namespace!="snip-chaos"` 를 더한다.

## 이후 작업

- 장애 시나리오 시연과 운영 문서 (#31)

## 수평 확장 후: Pod 마다 수집
API Pod 가 여러 노드에 흩어지면 NodePort(8000) 한 곳으로는 지표가 섞이고, `/var/log/pods`에는 팀 서버 노드 Pod 로그만 있습니다.
그래서 Prometheus 와 Alloy 가 **쿠버네티스 API 서버를 거쳐** Pod 마다 수집합니다. Loki·Pod 포트를 다른 서버에 열지 않습니다.

| 대상 | 방법 | 라벨 |
| --- | --- | --- |
| 지표 (`job="snip-api"`) | Pod 목록을 API 로 찾고, `pods/<pod>:8000/proxy/metrics` 로 수집 | `instance`·`pod`=Pod 이름, `node` |
| 로그 (`container="snip-api"`) | `loki.source.kubernetes` 로 API 의 pods/log 를 읽음 | `pod` 추가 |

- 같은 방식으로 `snip-click-writer`(클릭 큐 길이 · 저장 실패)와 `snip-db`(CloudNativePG, 복제 지연)도 수집합니다. 경보: `SnipClickBacklog`, `SnipDbReplicationLag`.
- 개발 환경(snip-dev)도 수집합니다(부하 테스트 측정용). job 이름 끝에 `-dev` 가 붙어(`snip-api-dev` 등) 운영 경보 · 대시보드 · MCP 에 섞이지 않습니다. 권한은 `rbac.yaml` 의 snip-dev Role 입니다 (바꾼 뒤 `kubectl apply -f rbac.yaml`).
- 로그: DB 복제 후 PostgreSQL 컨테이너 이름은 `postgres` 지만 기존처럼 `container="snip-db"` 로 남깁니다. click-writer 로그는 `container="click-writer"`.
- 기존 규칙·대시보드·MCP 쿼리는 `sum` 으로 합치므로 그대로 동작합니다. `SnipApiDown`은 "모든 Pod 수집 실패 또는 Pod 없음"으로 바꿨습니다.
- `instance` 값이 Pod 이름으로 바뀌어 이전 시리즈(`snip-api:8000`)와는 이어지지 않습니다.

적용 순서 (팀 서버):
```bash
kubectl apply -f ~/Snip-Backend/ops/k8s/ops-access/rbac.yaml
~/Snip-Backend/ops/k8s/ops-access/make-credentials.sh        # secrets/k8s_prometheus_token, k8s_alloy_token 추가
# 레포의 ops/monitoring 을 ~/snip-monitoring 으로 다시 복사한 뒤
docker run --rm -v "$PWD/prometheus:/etc/prometheus:ro" --entrypoint promtool prom/prometheus:v3.5.0 check config /etc/prometheus/prometheus.yml
docker compose up -d prometheus alloy      # 새 마운트 때문에 restart 가 아니라 up
# 확인: Prometheus Targets 의 snip-api 에 Pod 수만큼 UP, Grafana Explore 에서 {container="snip-api"} 에 pod 라벨
```
