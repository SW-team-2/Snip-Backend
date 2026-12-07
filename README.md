# Snip Backend Repository

단축 URL을 통해 발생하는 방문 데이터를 확인하고 분석할 수 있는 URL 트래킹 서비스 **Snip** 의 백엔드 repository입니다.

URL 단축 코드 발급, 단축 코드 리다이렉트, 클릭 이벤트 수집, 분석 대시보드 API를 제공하며 **DB 모델과 마이그레이션도 이 저장소에서 관리**합니다.

> **Status**
> v0.4.8 — 2026-09-23 팀 회의에서 응답 규칙 · 인증 범위 · 집계 기준 · MVP 범위를 확정했고(v0.2), 이후 링크 삭제(v0.4), 유입 경로 집계 정리(v0.4.1), 코드 길이 · 증감률 기준 수정(v0.4.2), 앱 안 브라우저 유입 경로 판별(v0.4.3), 무작위 사용자 id(v0.4.4), IP 별 요청 제한(v0.4.5, 기본 꺼짐), 링크 이름(v0.4.6, v0.4.7 에서 용어 변경), 만료 시각 수정(v0.4.8)을 반영했습니다. 변경 이력은 명세의 `info.description` 에 있습니다.
> 스펙 원본은 [`docs/api/openapi.yaml`](docs/api/openapi.yaml) 이며, 진행 상태는 Notion `스닙 서비스 API` 표에서 추적합니다.

<br>

## ✨ 주요 기능

### 👤 사용자 (닉네임)

- 첫 진입 시 닉네임 등록, 같은 닉네임으로 재진입
- 링크는 소유자별로 분리되어 조회됩니다

### 🔗 Short URL 관리

- 원본 URL 입력 후 고유 단축 코드 발급
- 링크 만료일 설정
- 링크 이름 저장 · 수정 (대시보드에서 링크 구분)
- 내가 만든 링크 목록 조회
- 링크 삭제 (soft delete — 클릭 기록은 보존, 단축 주소는 410 안내)

### ↪️ Redirect

- 단축 코드로 원본 URL을 찾아 302 응답
- 만료된 링크는 안내 페이지로 응답 (410)
- 리다이렉트와 동시에 클릭 이벤트를 비동기 수집

### 📥 클릭 이벤트 수집

- 접속 시각, 유입 경로(Referrer), 기기, 브라우저 수집
- 원본 IP는 저장하지 않고 **주간 salt 해시**로만 방문자를 식별

### 📊 분석 대시보드

- 전체 클릭 수 / 순 방문자 수 (주차별, 지난주 같은 기간 대비 증감률)
- 현재 활성 방문자 (최근 5분)
- 유입경로 분석 (최근 7일)
- 방문 시간대 분석 (시간별/일별 토글)

<br>

## 🛠 Tech Stack

| 기술 | 용도 |
| --- | --- |
| FastAPI | API Framework |
| Python 3.13 | 런타임 |
| Pydantic | 요청/응답 스키마 검증, camelCase 변환 |
| SQLAlchemy | ORM · DB 모델 |
| Alembic | DB 마이그레이션 |
| PostgreSQL | 데이터 저장소 |
| ruff | 린트 |
| pytest | 테스트 |
| OpenAPI 3.0 | API 명세 |

<br>

## 🚀 실행 방법

### 1. Repository Clone

```bash
git clone https://github.com/SW-team-2/Snip-Backend.git
cd Snip-Backend
```

### 2. 가상환경 생성 및 패키지 설치

```bash
python -m venv .venv
source .venv/bin/activate      # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

### 3. 환경변수 설정

프로젝트 루트에 `.env` 파일을 생성합니다.

```
DATABASE_URL=postgresql://snip:snip@localhost:5432/snip
SHORT_BASE_URL=http://localhost:8000
VISITOR_HASH_SALT=change-me
TZ_DISPLAY=Asia/Seoul
```

| 변수 | 설명 |
| --- | --- |
| `DATABASE_URL` | PostgreSQL 접속 주소 |
| `SHORT_BASE_URL` | 응답의 `shortUrl` 을 조립할 베이스 주소 |
| `VISITOR_HASH_SALT` | 방문자 해시 salt. **주 단위로 교체**하며 코드·레포에 넣지 않습니다 |
| `TZ_DISPLAY` | 집계 기준 시간대. 주 경계와 요일 라벨 계산에 사용 |
| `CORS_ORIGINS` | API 를 호출할 프론트엔드 주소. 여러 개면 쉼표로 구분. 기본 `http://localhost:3000` |
| `LOG_FORMAT` | `json`(기본, 운영) 또는 `text`(로컬에서 읽기 쉬운 형식). `docker compose up` 로컬 실행은 `text` |
| `LOG_LEVEL` | 로그 레벨. 기본 `INFO` |
| `APP_IMAGE` | 배포 시 Jenkins 가 넣는 이미지 이름. 태그가 `snip_build_info` 메트릭에 실린다. 로컬에서는 비워 둔다 |

### 4. DB 마이그레이션

```bash
alembic upgrade head
```

### 5. 개발 서버 실행

```bash
uvicorn app.main:app --reload --port 8000
```

실행 후 `http://localhost:8000/docs` 에서 Swagger UI로 API를 확인할 수 있습니다.

참고:

```bash
# 테스트 (앱): 인메모리 SQLite 로 빠르게
pytest

# 테스트 (앱, Postgres): Jenkins Test 단계와 같은 DB. 커밋 전에 권장 (#46)
# 개발 DB(5432)와 별도인 테스트 전용 DB(5433). 데이터는 메모리에만 저장하고, 실행할 때마다 스키마를 새로 만든다.
docker run -d --name snip-test-db -p 5433:5432 -e POSTGRES_USER=snip -e POSTGRES_PASSWORD=snip -e POSTGRES_DB=snip_test --tmpfs /var/lib/postgresql/data postgres:16
TEST_DATABASE_URL=postgresql://snip:snip@localhost:5433/snip_test pytest
docker rm -f snip-test-db   # 정리

# 테스트 (Jenkins 실패 분석 스크립트, ci/ 에서 실행)
cd ci && pip install -r requirements-dev.txt && python -m pytest -q

# 린트
ruff check app tests ci
```

### 6. Mutation test (mutmut, 선택)

코드를 일부러 바꾼 변이(mutant)를 만들어 기존 테스트가 잡는지(killed) 놓치는지(survived) 측정합니다.
대상과 설정은 `pyproject.toml` 의 `[tool.mutmut]` (services · schemas). mutmut 은 Windows 를 지원하지 않아 WSL · Linux 에서 실행합니다.

```bash
# WSL (Ubuntu) 에서, 저장소 폴더 기준
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
TZ=UTC HYPOTHESIS_PROFILE=mutmut mutmut run --max-children 8   # 결과는 mutants/ (gitignore)
mutmut results            # 살아남은 변이 목록
mutmut show <변이 이름>    # 변이 내용 (diff)
```

- `TZ=UTC`: 운영 컨테이너와 같은 시간대. 시스템 시간대가 KST 면 시간대 관련 변이를 잡지 못합니다.
- `HYPOTHESIS_PROFILE=mutmut`: property test 예제를 고정해 실행마다 결과가 흔들리지 않게 합니다.
- 스펙 퍼징(`tests/test_api_fuzz.py`) 은 mutmut 실행에서 제외합니다.
- Jenkins: push 마다 돌리지 않고 수동 Job(`ci/Jenkinsfile.mutmut`) 으로 실행합니다.

<br>

## 📖 API 명세

전체 명세는 [`docs/api/openapi.yaml`](docs/api/openapi.yaml) (v0.4.8)을 기준으로 합니다.

### 엔드포인트 (9개)

| Method | Path | 설명 |
| --- | --- | --- |
| `POST` | `/api/users` | 닉네임 등록(201) / 재진입(200) |
| `POST` | `/api/links` | 단축 링크 생성 |
| `GET` | `/api/links` | 내 링크 목록 조회 |
| `PATCH` | `/api/links/{linkId}` | 링크 이름(`name`) · 만료 시각(`expiresAt`) 수정. 보낸 필드만 변경, null 이면 삭제 · 만료 해제 |
| `DELETE` | `/api/links/{linkId}` | 링크 삭제 (소프트 삭제, 204). 이후 단축 주소로 접속하면 410 안내 페이지 |
| `GET` | `/api/links/{linkId}/analytics` | 분석 대시보드 일괄 조회 |
| `GET` | `/{code}` | 단축 코드 리다이렉트 |
| `GET` | `/healthz` | 헬스 체크 |
| `GET` | `/metrics` | Prometheus 메트릭 |

### 이후 과제

| 항목 | 시점 |
| --- | --- |
| 국가별 방문 통계 | 판별 방식 확정 후 |
| OS 분포 · 재방문 지표 | v0.9 이후 |
| 인증 (현재는 식별만) | v1.0 |

`GET /api/links/{linkId}` (단건 조회)는 **구현하지 않습니다.** 목록과 analytics 응답으로 충분합니다.

### 식별자

| 값 | 정체 | 사용처 |
| --- | --- | --- |
| `linkId` / `userId` (정수) | DB PK. 새 `userId` 는 순번이 아닌 무작위 정수(v0.4.4, #73) | 관리 API 경로, 프론트 테이블 key |
| `code` (`aB3xY9`) | 단축 URL 그 자체 | 리다이렉트 `GET /{code}` 전용 |

### 사용자 식별

`POST /api/users` 로 닉네임을 등록하거나 기존 닉네임으로 재진입하고, 이후 요청에 헤더를 실어 보냅니다.

```
X-User-Id: 1546323825
```

> **인증이 아니라 식별입니다.** 비밀번호가 없으므로 타인의 닉네임을 입력하면 그 사용자로 진입할 수 있습니다. 실질적 접근 통제 강도는 "닉네임을 아는가"에 달려 있습니다. 인증 도입은 v1.0 과제입니다.

소유자 검사는 모든 `/api/links/{linkId}*` 경로에 적용하며, **소유자가 아니면 403이 아니라 404** 를 반환합니다. 403을 주면 해당 id의 링크 존재 여부가 노출됩니다.

### 응답 규칙

성공 응답은 `data` 필드에 담아 반환하며, 필드명은 **camelCase** 입니다.

```json
{
  "data": {
    "id": 12,
    "code": "aB3xY9",
    "name": null,
    "shortUrl": "http://localhost:8000/aB3xY9",
    "originalUrl": "https://www.sogang.ac.kr/very/long/path",
    "createdAt": "2026-09-23T05:12:33Z",
    "expiresAt": null,
    "status": "active",
    "totalClicks": 0
  }
}
```

봉투를 씌우지 않는 예외 — `204 No Content` · `302 Found` · `GET /metrics`

실패 응답은 다음 형식을 따릅니다.

```json
{
  "error": {
    "code": "LINK_NOT_FOUND",
    "message": "존재하지 않는 링크입니다.",
    "field": null
  }
}
```

**에러 코드** — `INVALID_URL` · `CODE_ALREADY_EXISTS` · `INVALID_CODE_FORMAT` · `LINK_NOT_FOUND` · `LINK_EXPIRED` · `LINK_DELETED` · `USER_REQUIRED` · `VALIDATION_ERROR` · `RATE_LIMITED` · `INTERNAL_ERROR`

`LINK_EXPIRED` · `LINK_DELETED` 는 명세에 자리만 잡아 둔 코드로 **현재 응답하지 않습니다.** `RATE_LIMITED`(429)는 서버 설정 `RATE_LIMIT_ENABLED` 로 요청 제한을 켠 환경에서만 나옵니다(기본 꺼짐, v0.4.5). 만료·삭제된 링크는 `GET /{code}` 가 410 HTML 안내 페이지로 응답하고, 관리 API 에서는 `LINK_NOT_FOUND`(404) 로 처리합니다.

DB 컬럼은 snake_case를 유지하며, Pydantic `alias_generator=to_camel` 로 응답에서만 변환합니다.

<br>

## 📐 집계 기준

| 지표 | 범위 |
| --- | --- |
| 전체 클릭 수 | 이번 주 (월 00:00 KST ~ 현재) |
| 순 방문자 수 | 이번 주 distinct `visitor_hash` |
| 증감률 `changeRate` | 지난주 같은 기간 대비 (지난주 월 00:00 KST ~ 지난주의 지금과 같은 요일 · 시각) |
| 스파크라인 `trend` | 최근 7일 일별 (항상 7개, 0인 날 포함) |
| 현재 활성 방문자 | 최근 5분 distinct `visitor_hash` |
| 유입 경로 | 최근 7일 |

시각은 **UTC로 저장하고 집계할 때 KST로 변환**합니다.

방문자 식별은 `sha256(ip + userAgent + 주간 salt)` 이며 **원본 IP는 저장하지 않습니다.** salt를 주 단위로 교체하므로 동일인 판별 범위가 한 주로 제한되어 장기 추적이 불가능합니다.

<br>

## 🌐 서비스 동작 구조

```
User
 │
 │ Short URL Click
 ▼
GET /{code}
 │
 ├── 클릭 이벤트 수집 (시각 / Referrer / 기기 / 브라우저 / 방문자 해시)
 │        │
 │        ▼
 │   PostgreSQL ── 집계 ──▶ GET /api/links/{linkId}/analytics ──▶ Dashboard
 │
 └── 302 Redirect
          │
          ▼
    Original Website
```

<br>

## 📈 운영 관측 (로그 · 메트릭)

운영 모니터링 스택(Prometheus · Loki · Alloy · Grafana)은 [`ops/monitoring/`](ops/monitoring/README.md) 에 있습니다. 장애 감지부터 AI 분석 · 롤백 승인까지 전체 구성은 [`ops/README.md`](ops/README.md) 를 봅니다.

### 로그

stdout 으로 **한 줄에 JSON 하나**를 남깁니다. 모든 요청에 `request_id` 가 붙고, 응답 헤더 `X-Request-Id` 로도 돌려줍니다 (요청에 형식에 맞는 `X-Request-Id` 가 있으면 이어 씁니다).

```json
{"ts": "2026-11-12T11:31:27.471+00:00", "level": "info", "logger": "snip.access", "msg": "GET /abc123 500",
 "request_id": "04f619c1...", "method": "GET", "path": "/abc123", "route": "/{code}", "status": 500, "duration_ms": 6.1}
```

- 접근 로그(`snip.access`)는 요청마다 한 줄. `route` 는 메트릭과 같은 라우트 템플릿입니다. `/metrics` 수집 요청은 남기지 않습니다.
- 처리되지 않은 예외는 `exc_type` · `exc_message` · `stacktrace` 와 함께 `method` · `path` · `route` · `status`(500) 를 가집니다. 에러 로그만으로 어느 API 에서 났는지 알 수 있습니다.
- 클라이언트 IP 는 로그에도 남기지 않습니다.

Loki 에서 찾기: `{container="snip-api"} | json | status >= 500`, `{container="snip-api"} |= "<request_id>"`

### 메트릭 (`GET /metrics`)

| 메트릭 | 설명 |
| --- | --- |
| `snip_http_requests_total{method,path,status}` | 요청 수 |
| `snip_http_request_duration_seconds{method,path}` | 응답 시간 |
| `snip_analytics_duration_seconds` | 분석 집계 질의 시간 |
| `snip_build_info{version,image_tag}` | 실행 중인 버전·이미지 태그 (값은 항상 1) |
| `snip_unhandled_exceptions_total{exc_type}` | 500 으로 바뀐 처리되지 않은 예외 수 |
| `snip_click_record_failures_total` | 클릭 저장 실패 수 (응답 코드에 드러나지 않음) |
| `snip_db_pool_connections_in_use` / `_max` | DB 연결 사용량 / 최대치 |

<br>

## 📁 프로젝트 구조

```
Snip-Backend/
├── app/
│   ├── main.py              # FastAPI 앱 진입점
│   ├── api/                 # 라우터
│   │   ├── users.py         # /api/users
│   │   ├── links.py         # /api/links
│   │   ├── analytics.py     # /api/links/{linkId}/analytics
│   │   ├── redirect.py      # /{code}
│   │   ├── ops.py           # /healthz, /metrics
│   │   └── deps.py          # X-User-Id 확인 · 링크 소유자 검사
│   ├── models.py            # SQLAlchemy 모델 (users / urls / clicks)
│   ├── schemas/             # Pydantic 요청·응답 스키마
│   ├── services/            # 코드 발급, UA 파싱, 방문자 해시, 집계 로직
│   └── core/                # 설정, 예외 처리, DB 세션, 로그, 메트릭
├── alembic/                 # DB 마이그레이션
├── ci/                      # Jenkins 빌드 · 테스트 실패 분석 (Claude API → Discord). 설명: ci/README.md
├── loadtest/                # k6 부하 테스트. 설명: loadtest/README.md
├── ops/                     # 운영 자동화 (AI 기반 장애 대응). 전체 개요: ops/README.md
│   ├── monitoring/          # 운영 모니터링 스택 (Prometheus · Alertmanager · Loki · Alloy · Grafana)
│   │   ├── mcp/             # AI 장애 분석용 MCP 서버 (읽기 전용 도구 4종) · 롤백 실행 서버
│   │   └── agent/           # AI 장애 1차 분석 에이전트 (알림 → Claude 분석 → Discord 보고 · 롤백 승인)
│   ├── scripts/             # deployctl.sh: 배포 이력 기록 · 롤백
│   └── scenarios/           # 장애 시나리오 3종 (잘못된 배포 · DB 중지 · 부하)
├── docs/
│   └── api/openapi.yaml     # API 명세 원본
├── tests/
├── Jenkinsfile              # CI/CD 파이프라인 (main → dev, deploy → 운영)
├── Dockerfile · docker-compose.yml
├── requirements.txt
└── README.md
```

<br>

## 🔗 관련 Repository

| Repository | 담당 |
| --- | --- |
| [Snip-Frontend](https://github.com/SW-team-2/Snip-Frontend) | Next.js 프론트엔드 |
| [2gether](https://github.com/SW-team-2/2gether) | 팀 문서 · 칸반보드 · Wiki |

DB 모델과 마이그레이션은 **이 저장소**에서 관리합니다. 스키마와 API는 함께 배포되고 함께 마이그레이션되므로 분리하지 않습니다.

<br>

## 🤝 개발 규칙

- **브랜치** — `feat/` · `fix/` · `refactor/` · `ci/` · `infra/` · `docs/` (이슈 번호 포함: `feat/2-openapi-spec`)
- **커밋** — `feat:` · `fix:` · `docs:` · `refactor:` · `test:` · `chore:` · `ci:`
- `main` 직접 push 금지, Pull Request를 통해 merge
- **API 명세 변경 시 `docs/api/openapi.yaml` 을 먼저 수정**하고, 프론트엔드에 공유한 뒤 구현합니다
- Notion 표는 진행 상태 추적용이며, 스펙의 원본이 아닙니다
