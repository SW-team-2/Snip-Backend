# Snip Backend Repository

단축 URL을 통해 발생하는 방문 데이터를 확인하고 분석할 수 있는 URL 트래킹 서비스 **Snip** 의 백엔드 repository입니다.

URL 단축 코드 발급, 단축 코드 리다이렉트, 클릭 이벤트 수집, 분석 대시보드 API를 제공하며 **DB 모델과 마이그레이션도 이 저장소에서 관리**합니다.

> **Status**
> v0.2 — 2026-09-23 팀 회의에서 응답 규칙 · 인증 범위 · 집계 기준 · MVP 범위가 확정되었습니다.
> 스펙 원본은 [`docs/api/openapi.yaml`](docs/api/openapi.yaml) 이며, 진행 상태는 Notion `스닙 서비스 API` 표에서 추적합니다.

<br>

## ✨ 주요 기능

### 👤 사용자 (닉네임)

- 첫 진입 시 닉네임 등록, 같은 닉네임으로 재진입
- 링크는 소유자별로 분리되어 조회됩니다

### 🔗 Short URL 관리

- 원본 URL 입력 후 고유 단축 코드 발급
- 링크 만료일 설정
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

- 전체 클릭 수 / 순 방문자 수 (주차별, 지난 주 대비 증감률)
- 현재 활성 방문자 (최근 5분)
- 유입경로 분석 (최근 7일)
- 방문 시간대 분석 (시간별/일별 토글)

<br>

## 🛠 Tech Stack

| 기술 | 용도 |
| --- | --- |
| FastAPI | API Framework |
| Python 3.11 | 런타임 |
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
# 테스트
pytest

# 린트
ruff check .
```

<br>

## 📖 API 명세

전체 명세는 [`docs/api/openapi.yaml`](docs/api/openapi.yaml) (v0.2.0)을 기준으로 합니다.

### MVP 엔드포인트 (7개)

| Method | Path | 설명 |
| --- | --- | --- |
| `POST` | `/api/users` | 닉네임 등록(201) / 재진입(200) |
| `POST` | `/api/links` | 단축 링크 생성 |
| `GET` | `/api/links` | 내 링크 목록 조회 |
| `GET` | `/api/links/{linkId}/analytics` | 분석 대시보드 일괄 조회 |
| `GET` | `/{code}` | 단축 코드 리다이렉트 |
| `GET` | `/healthz` | 헬스 체크 |
| `GET` | `/metrics` | Prometheus 메트릭 |

### 이후 과제

| 항목 | 시점 |
| --- | --- |
| `DELETE /api/links/{linkId}` | v0.4 (10/15~10/21) |
| 국가별 방문 통계 | 판별 방식 확정 후 |
| OS 분포 · 재방문 지표 | v0.9 이후 |
| 인증 (현재는 식별만) | v1.0 |

`GET /api/links/{linkId}` (단건 조회)는 **구현하지 않습니다.** 목록과 analytics 응답으로 충분합니다.

### 식별자

| 값 | 정체 | 사용처 |
| --- | --- | --- |
| `linkId` / `userId` (정수) | DB PK | 관리 API 경로, 프론트 테이블 key |
| `code` (`aB3xY9`) | 단축 URL 그 자체 | 리다이렉트 `GET /{code}` 전용 |

### 사용자 식별

`POST /api/users` 로 닉네임을 등록하거나 기존 닉네임으로 재진입하고, 이후 요청에 헤더를 실어 보냅니다.

```
X-User-Id: 7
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

DB 컬럼은 snake_case를 유지하며, Pydantic `alias_generator=to_camel` 로 응답에서만 변환합니다.

<br>

## 📐 집계 기준

| 지표 | 범위 |
| --- | --- |
| 전체 클릭 수 | 이번 주 (월 00:00 KST ~ 현재) |
| 순 방문자 수 | 이번 주 distinct `visitor_hash` |
| 증감률 `changeRate` | 지난 주 같은 지표 대비 |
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
│   │   └── ops.py           # /healthz, /metrics
│   ├── models/              # SQLAlchemy 모델 (users / urls / clicks)
│   ├── schemas/             # Pydantic 요청·응답 스키마
│   ├── services/            # 코드 발급, UA 파싱, 방문자 해시, 집계 로직
│   └── core/                # 설정, 예외 처리, DB 세션
├── alembic/                 # DB 마이그레이션
├── docs/
│   └── api/openapi.yaml     # API 명세 원본
├── tests/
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
