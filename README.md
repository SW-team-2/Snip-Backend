# Snip API Repository

단축 URL을 통해 발생하는 방문 데이터를 확인하고 분석할 수 있는 URL 트래킹 서비스 **Snip** 의 API repository입니다.

URL 단축 코드 발급, 단축 코드 리다이렉트, 클릭 이벤트 수집, 통계 집계 API를 제공합니다.

> **Scope**
> 이 저장소는 **API 레이어(FastAPI 라우터 · 스키마 · 서비스)** 만 담당합니다.
> DB 모델과 마이그레이션은 [`2gether`](https://github.com/SW-team-2/2gether) 저장소에서 관리합니다.

> **Status**
> v0.1 초안입니다. 아래 결정 사항은 팀 회의 검토 전이며 변경될 수 있습니다.
> 순 방문자 정의 · 국가 판별 방식 · soft delete · 인증 범위

<br>

## ✨ 주요 기능

### 🔗 Short URL 관리

- 원본 URL 입력 후 고유 단축 코드 발급
- 링크 만료일 설정
- 생성한 링크 목록 조회 및 삭제

### ↪️ Redirect

- 단축 코드로 원본 URL을 찾아 302 응답
- 만료되거나 삭제된 링크는 안내 페이지로 응답
- 리다이렉트와 동시에 클릭 이벤트를 비동기 수집

### 📥 클릭 이벤트 수집

- 접속 시각, 유입 경로(Referrer), 기기 종류, 브라우저, 국가 수집
- 원본 IP는 저장하지 않고 일별 salt 해시로만 방문자를 식별

### 📊 통계 집계

- 링크별 총 클릭 수 / 순 방문자 수
- 시간별 · 일별 · 주별 방문 추이
- 유입경로 · 국가 · 브라우저 · 기기별 분포

<br>

## 🛠 Tech Stack

| 기술 | 용도 |
| --- | --- |
| FastAPI | API Framework |
| Python 3.11 | 런타임 |
| Pydantic | 요청/응답 스키마 검증 |
| SQLAlchemy | DB 접근 (모델은 `2gether`) |
| PostgreSQL | 데이터 저장소 |
| OpenAPI 3.0 | API 명세 |

<br>

## 🚀 실행 방법

### 1. Repository Clone

```bash
git clone https://github.com/SW-team-2/Snip-API.git
cd Snip-API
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
GEOIP_DB_PATH=./data/GeoLite2-Country.mmdb
```

| 변수 | 설명 |
| --- | --- |
| `DATABASE_URL` | PostgreSQL 접속 주소 |
| `SHORT_BASE_URL` | 응답의 `short_url` 을 조립할 베이스 주소 |
| `VISITOR_HASH_SALT` | 순 방문자 해시에 사용할 salt |
| `GEOIP_DB_PATH` | 국가 판별용 GeoLite2 DB 경로 |

### 4. 개발 서버 실행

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

전체 명세는 [`docs/api/openapi.yaml`](docs/api/openapi.yaml) 을 기준으로 합니다.

| Method | Path | 설명 |
| --- | --- | --- |
| `POST` | `/api/links` | 단축 링크 생성 |
| `GET` | `/api/links` | 링크 목록 조회 |
| `GET` | `/api/links/{code}` | 링크 단건 조회 |
| `DELETE` | `/api/links/{code}` | 링크 삭제 (soft delete) |
| `GET` | `/api/links/{code}/stats` | 대시보드 통계 일괄 조회 |
| `GET` | `/{code}` | 단축 코드 리다이렉트 |
| `GET` | `/healthz` | 헬스 체크 |
| `GET` | `/metrics` | Prometheus 메트릭 |

### 응답 규칙

성공 응답은 **데이터를 그대로 반환**합니다. `code` / `message` / `data` 로 감싸지 않으며, 상태는 HTTP status code로 표현합니다.

```json
{
  "code": "aB3xY9",
  "short_url": "http://localhost:8000/aB3xY9",
  "original_url": "https://www.sogang.ac.kr/very/long/path",
  "created_at": "2026-09-20T05:12:33Z",
  "expires_at": null,
  "status": "active",
  "total_clicks": 0
}
```

실패 응답은 다음 형식을 따릅니다.

```json
{
  "error": {
    "code": "LINK_NOT_FOUND",
    "message": "존재하지 않는 단축 코드입니다."
  }
}
```

`code` 는 프론트엔드 분기용이며, `message` 는 사용자에게 그대로 노출 가능한 문구입니다.

<br>

## 🌐 서비스 동작 구조

```
User
 │
 │ Short URL Click
 ▼
GET /{code}
 │
 ├── 클릭 이벤트 수집 (시각 / Referrer / 기기 / 브라우저 / 국가)
 │        │
 │        ▼
 │   PostgreSQL ── 집계 ──▶ GET /api/links/{code}/stats ──▶ Dashboard
 │
 └── 302 Redirect
          │
          ▼
    Original Website
```

<br>

## 📁 프로젝트 구조

```
Snip-API/
├── app/
│   ├── main.py              # FastAPI 앱 진입점
│   ├── api/                 # 라우터
│   │   ├── links.py         # /api/links
│   │   ├── stats.py         # /api/links/{code}/stats
│   │   └── redirect.py      # /{code}
│   ├── schemas/             # Pydantic 요청·응답 스키마
│   ├── services/            # 코드 발급, UA·GeoIP 파싱, 집계 로직
│   └── core/                # 설정, 예외 처리, DB 세션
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
| [2gether](https://github.com/SW-team-2/2gether) | DB 스키마 및 마이그레이션 |

<br>

## 🤝 개발 규칙

- 브랜치: `feat/` · `fix/` · `refactor/` · `ci/` · `infra/` · `docs/`
- 커밋: `feat: ` · `fix: ` · `chore: ` 접두사 사용
- `main` 직접 push 금지, Pull Request를 통해 merge
- API 명세 변경 시 `docs/api/openapi.yaml` 을 먼저 수정하고, 프론트엔드에 공유 후 구현
