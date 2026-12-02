"""Schemathesis: docs/api/openapi.yaml 로 요청을 만들어 앱을 직접 호출하는 스펙 퍼징 (#91).

- 서버 없이 app.main.app 을 ASGI 로 직접 호출한다.
- DB 는 client fixture 와 같은 인메모리 SQLite, Claude 는 가짜 클라이언트 (비용 없음).
- 검사: 500 없음, 상태 코드·헤더·본문 스펙 일치, 스펙에 맞는 요청은 수락, 어긋난 요청은 거부.
- 연산마다 예제 수를 제한해 Jenkins Test 단계 시간을 관리한다.
"""

from pathlib import Path

import pytest
import schemathesis
import yaml
from hypothesis import HealthCheck, settings
from schemathesis.core.parameters import ParameterLocation
from schemathesis.generation import GenerationMode

from app.api.summary import get_claude_client
from app.main import app
from app.models import Url, User

SPEC_PATH = Path(__file__).resolve().parents[1] / "docs" / "api" / "openapi.yaml"
MAX_EXAMPLES = 50

schema = schemathesis.openapi.from_path(SPEC_PATH)
schema.app = app

# 알려진 불일치: 별도 Fix 이슈로 고칠 때까지 해당 검사만 뺀다. 고치면 여기서 지운다.
# 모든 연산 공통: 405 응답에 Allow 헤더 없음 (#95)
ALWAYS_EXCLUDED = [schemathesis.checks.unsupported_method]
KNOWN_ISSUES = {
    # 잘못된 page · pageSize · sort → 422 인데 스펙에 422 응답 없음 (#96)
    "GET /api/links": [schemathesis.checks.status_code_conformance],
}


class _FakeClaude:
    """anthropic.Anthropic 처럼 client.messages.create(...) 로 부를 수 있는 가짜."""

    class _Text:
        type = "text"
        text = "- 테스트 요약"

    class _Response:
        content = []

    def __init__(self):
        self.messages = self
        self._Response.content = [self._Text()]

    def create(self, **kwargs):
        return self._Response()


@pytest.fixture
def fuzz_env(client, db_session):
    """연산마다 새 DB: 사용자 1명, 그 사용자의 링크 1개."""
    user = User(username="퍼징사용자")
    db_session.add(user)
    db_session.commit()
    link = Url(user_id=user.id, code="fuzz1", original_url="https://example.com")
    db_session.add(link)
    db_session.commit()
    app.dependency_overrides[get_claude_client] = lambda: _FakeClaude()
    return user, link


def _positive(case, location: ParameterLocation) -> bool:
    info = case.meta.components.get(location) if case.meta else None
    return info is not None and info.mode == GenerationMode.POSITIVE


def _point_at_real_data(case, user: User, link: Url) -> None:
    """스펙에 맞게 만든 부분만 실제 사용자·링크로 바꿔 성공 경로까지 들어가게 한다.

    스펙에 어긋나게 만든 부분은 그대로 둬야 "거부되는지" 검사가 의미 있다.
    """
    if _positive(case, ParameterLocation.HEADER) and "X-User-Id" in (case.headers or {}):
        case.headers["X-User-Id"] = str(user.id)
    params = case.path_parameters or {}
    if _positive(case, ParameterLocation.PATH):
        # 절반은 실제 링크, 절반은 생성된 값 그대로 (없는 링크 → 404)
        if "linkId" in params and str(params["linkId"])[-1:] in "02468":
            params["linkId"] = link.id
        if "code" in params and len(str(params["code"])) % 2 == 0:
            params["code"] = link.code
    if _positive(case, ParameterLocation.BODY) and isinstance(case.body, dict):
        # JSON Schema 로 표현할 수 없는 서버 규칙에 맞춘다.
        # - expiresAt: "현재 이후" → 생성된 과거 시각은 미래로
        # - name: 앞뒤 공백을 지운 뒤 길이 검사 → 공백을 지워 2자 미만이면 채운다
        if case.body.get("expiresAt"):
            case.body["expiresAt"] = "2099-01-01T00:00:00Z"
        if isinstance(case.body.get("name"), str):
            name = case.body["name"].strip()
            case.body["name"] = name if len(name) >= 2 else f"{name}닉네임"


@schema.parametrize()
@settings(
    max_examples=MAX_EXAMPLES,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
def test_api_matches_spec(case, fuzz_env):
    user, link = fuzz_env
    _point_at_real_data(case, user, link)
    excluded = ALWAYS_EXCLUDED + KNOWN_ISSUES.get(case.operation.label, [])
    if _name_has_outer_space(case):
        # 스펙에 없는 닉네임 앞뒤 공백 제거 규칙 (#96): 공백 + 30자 → 공백 제거 후 30자로 통과
        excluded = excluded + [schemathesis.checks.negative_data_rejection]
    case.call_and_validate(excluded_checks=excluded)


def _name_has_outer_space(case) -> bool:
    body = case.body if isinstance(case.body, dict) else {}
    name = body.get("name")
    return isinstance(name, str) and name != name.strip()


# ---------- 알려진 불일치 재현 (고치면 xfail 을 지우고 위 제외 목록에서도 뺀다) ----------


@pytest.mark.xfail(reason="#95", strict=True)
@pytest.mark.parametrize("method", ["PUT", "PATCH", "TRACE"])
def test_405_has_allow_header(client, method):
    # RFC 9110: 405 응답에는 허용 메서드를 알리는 Allow 헤더가 있어야 한다.
    res = client.request(method, "/healthz")

    assert res.status_code == 405
    assert "allow" in res.headers


@pytest.mark.xfail(reason="#96", strict=True)
def test_list_links_documents_422():
    spec = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))

    assert "422" in spec["paths"]["/api/links"]["get"]["responses"]
