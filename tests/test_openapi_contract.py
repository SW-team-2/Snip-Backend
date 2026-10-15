"""docs/api/openapi.yaml(스펙 원본)과 실제 라우트가 어긋나지 않는지 확인한다.

스펙에만 있거나 코드에만 있는 엔드포인트가 생기면 이 테스트가 실패한다.
엔드포인트를 추가·삭제할 때는 openapi.yaml 을 먼저 고친다 (design-first).
"""

from pathlib import Path

import yaml

from app.main import app

SPEC_PATH = Path(__file__).resolve().parents[1] / "docs" / "api" / "openapi.yaml"
HTTP_METHODS = {"get", "post", "put", "patch", "delete"}

# 스펙에는 있지만 아직 main 에 머지되지 않은 엔드포인트. 머지되면 여기서 지운다.
PENDING_IN_CODE = {("/metrics", "get")}


def _spec_operations() -> set[tuple[str, str]]:
    spec = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))
    return {
        (path, method)
        for path, item in spec["paths"].items()
        for method in item
        if method in HTTP_METHODS
    }


def _code_operations() -> set[tuple[str, str]]:
    # HEAD 는 GET 과 같은 핸들러라 스펙에 따로 적지 않는다.
    # include_in_schema=False 인 경로는 여기 잡히지 않으므로, 스펙에 있는 경로는 숨기지 않는다.
    return {
        (path, method)
        for path, item in app.openapi()["paths"].items()
        for method in item
        if method in HTTP_METHODS
    }


def test_every_spec_operation_is_implemented():
    missing = _spec_operations() - _code_operations() - PENDING_IN_CODE
    assert not missing, f"스펙에는 있지만 코드에 없는 엔드포인트: {sorted(missing)}"


def test_every_implemented_operation_is_in_spec():
    undocumented = _code_operations() - _spec_operations()
    assert not undocumented, f"코드에는 있지만 스펙에 없는 엔드포인트: {sorted(undocumented)}"


def test_pending_list_is_not_stale():
    # PENDING 항목이 구현되었으면 목록에서 지우도록 알려 준다.
    done = PENDING_IN_CODE & _code_operations()
    assert not done, f"이미 구현됨 — PENDING_IN_CODE 에서 지우세요: {sorted(done)}"


def test_spec_version_matches_app_version():
    from app import __version__

    spec = yaml.safe_load(SPEC_PATH.read_text(encoding="utf-8"))
    assert spec["info"]["version"] == __version__
