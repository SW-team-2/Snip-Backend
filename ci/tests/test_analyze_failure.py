import json
from types import SimpleNamespace

import analyze_failure as af
import pytest

REPORT = {
    "failed_stage": "Test",
    "category": "test",
    "summary": "test_code_max_length 가 실패했다",
    "cause": "기대값 10, 실제값 16",
    "evidence": ["E  assert 16 == 10", "FAILED tests/test_link_request.py::test_x", "a", "b"],
    "fix_location": "app/schemas/link.py CODE_MAX_LENGTH",
    "reproduce": "python -m pytest tests/test_link_request.py -q",
    "confidence": "high",
}


class FakeMessages:
    def __init__(self, response=None, error=None):
        self.response = response
        self.error = error
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.response


def fake_client(text=None, *, stop_reason="end_turn", error=None, model="claude-sonnet-5-5"):
    content = [] if text is None else [SimpleNamespace(type="text", text=text)]
    response = SimpleNamespace(
        content=content,
        stop_reason=stop_reason,
        model=model,
        usage=SimpleNamespace(input_tokens=1200, output_tokens=300),
    )
    return SimpleNamespace(messages=FakeMessages(response=response, error=error))


# --- 로그 다듬기 ------------------------------------------------------------


def test_tail_lines_keeps_last_n_and_strips_color():
    text = "\n".join(f"line {i}" for i in range(1, 301)) + "\n\n"
    text = text.replace("line 300", "\x1b[31mline 300\x1b[0m")
    out = af.tail_lines(text, 200)
    lines = out.split("\n")
    assert len(lines) == 200
    assert lines[0] == "line 101"
    assert lines[-1] == "line 300"


def test_tail_lines_limits_characters():
    out = af.tail_lines("x" * 50_000, 200, max_chars=1_000)
    assert len(out) == 1_000


def test_redact_hides_env_values_and_known_secret_patterns():
    env = {
        "ANTHROPIC_API_KEY": "sk-ant-api03-secretvalue",
        "CI_REDACT_ENV": "API_URL",
        "API_URL": "http://10.0.0.5:5003",
    }
    log = "\n".join(
        [
            "key=sk-ant-api03-secretvalue",
            "other sk-ant-zzzzzzzzzzzz",
            "calling http://10.0.0.5:5003/api/links",
            "https://discord.com/api/webhooks/123/abcDEF_-",
            "token: ghp_abcdefghijklmnopqrstuvwxyz0123",
            "Authorization: Bearer abc.def",
            "git clone https://user:pa55word@github.com/x.git",
            "max_tokens=1024 은 그대로",
        ]
    )
    out = af.redact(log, env)
    assert "secretvalue" not in out
    assert "zzzzzzzzzzzz" not in out
    assert "10.0.0.5" not in out
    assert "webhooks/123" not in out
    assert "ghp_" not in out
    assert "abc.def" not in out
    assert "pa55word" not in out
    assert "max_tokens=1024" in out


def test_redact_hides_values_of_secret_looking_names():
    """이름 앞뒤에 다른 단어가 붙은 변수(POSTGRES_PASSWORD 등)의 값도 가린다."""
    log = "\n".join(
        [
            "POSTGRES_PASSWORD=hunter2secret",
            "DB_PASSWORD: hunter3secret",
            "SECRET_KEY=zzzzzzzzzz",
            "MY_API_TOKEN=tok_123456789",
            "VISITOR_HASH_SALT=abcdef123456",
            "'password': 'quoted99'",
            "docker login dckr_pat_AbCdEfGhIjKlMnOpQrStUv",
            "aws AKIAIOSFODNN7EXAMPLE",
            "input_tokens=7161 output_tokens=622",
            "tests/test_token.py:12: AssertionError",
            "assert 'test-salt:2026-W40' == 'test-salt:2026-W41'",
        ]
    )
    out = af.redact(log, {})
    for secret in (
        "hunter2secret",
        "hunter3secret",
        "zzzzzzzzzz",
        "tok_123456789",
        "abcdef123456",
        "quoted99",
        "dckr_pat_",
        "AKIAIOSFODNN7EXAMPLE",
    ):
        assert secret not in out
    # 변수 이름은 남아 무엇이 가려졌는지 알 수 있다
    assert "POSTGRES_PASSWORD=[REDACTED]" in out
    # 비밀값이 아닌 줄은 그대로
    assert "input_tokens=7161 output_tokens=622" in out
    assert "tests/test_token.py:12: AssertionError" in out
    assert "assert 'test-salt:2026-W40' == 'test-salt:2026-W41'" in out


def test_redact_ignores_short_env_values():
    out = af.redact("value a in log", {"ANTHROPIC_API_KEY": "a"})
    assert out == "value a in log"


# --- 분석 -------------------------------------------------------------------


def test_analyze_returns_report_and_usage():
    client = fake_client(json.dumps(REPORT))
    result = af.analyze("FAILED test", client=client, context={"job": "snip-backend-dev"})

    assert result.ok is True
    assert result.report["category"] == "test"
    assert len(result.report["evidence"]) == 3  # 근거는 최대 3줄
    assert result.usage.input_tokens == 1200
    assert result.usage.output_tokens == 300

    call = client.messages.calls[0]
    assert call["model"] == af.DEFAULT_MODEL
    assert call["output_config"]["format"]["schema"] is af.REPORT_SCHEMA
    assert "snip-backend-dev" in call["messages"][0]["content"]
    assert "<log>\nFAILED test\n</log>" in call["messages"][0]["content"]


def test_analyze_never_raises_on_api_error():
    client = fake_client(error=RuntimeError("401 invalid x-api-key"))
    result = af.analyze("log", client=client)
    assert result.ok is False
    assert "401" in result.error


@pytest.mark.parametrize(
    ("text", "stop_reason", "message"),
    [
        (None, "end_turn", "text"),
        ("not json", "end_turn", "JSON"),
        ("[1, 2]", "end_turn", "형식"),
        ('{"a":', "max_tokens", "max_tokens"),
    ],
)
def test_analyze_reports_bad_responses(text, stop_reason, message):
    result = af.analyze("log", client=fake_client(text, stop_reason=stop_reason))
    assert result.ok is False
    assert message in result.error


def test_analyze_skips_empty_log():
    client = fake_client(json.dumps(REPORT))
    result = af.analyze("   \n", client=client)
    assert result.ok is False
    assert client.messages.calls == []


# --- main -------------------------------------------------------------------


def test_main_sends_redacted_tail_and_writes_json(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-api03-mainsecret")
    monkeypatch.setenv("JOB_NAME", "snip-backend-dev")
    monkeypatch.setenv("CI_BRANCH", "demo/fail")
    log = tmp_path / "ci.log"
    log.write_text("\n".join(f"line {i}" for i in range(500)) + "\nkey sk-ant-api03-mainsecret\n")
    out = tmp_path / "analysis.json"
    client = fake_client(json.dumps(REPORT))

    assert af.main([str(log), "--out", str(out), "--lines", "50"], client=client) == 0

    sent = client.messages.calls[0]["messages"][0]["content"]
    assert "mainsecret" not in sent
    assert "line 449" not in sent and "line 499" in sent
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["ok"] is True
    assert saved["context"] == {"job": "snip-backend-dev", "branch": "demo/fail"}


def test_main_without_api_key_still_exits_zero(tmp_path, monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    log = tmp_path / "ci.log"
    log.write_text("boom\n")
    out = tmp_path / "analysis.json"

    assert af.main([str(log), "--out", str(out)]) == 0
    saved = json.loads(out.read_text(encoding="utf-8"))
    assert saved["ok"] is False
    assert "ANTHROPIC_API_KEY" in saved["error"]


def test_main_with_missing_log_file_still_exits_zero(tmp_path):
    out = tmp_path / "analysis.json"
    assert af.main([str(tmp_path / "none.log"), "--out", str(out)], client=fake_client("{}")) == 0
    assert "로그 파일" in json.loads(out.read_text(encoding="utf-8"))["error"]


@pytest.mark.parametrize(
    ("cause", "evidence", "expected"),
    [
        (
            "app/schemas/link.py의 CODE_MAX_LENGTH가 16이다",
            [],
            "app/schemas/link.py (원인 설명에서 추출)",
        ),
        ("원인 불명", ["FAILED tests/test_link_request.py::test_x"], "tests/test_link_request.py"),
        ("원인 불명", ["no path here"], af.UNKNOWN_LOCATION),
    ],
)
def test_empty_fix_location_is_filled_from_cause(cause, evidence, expected):
    report = dict(REPORT, fix_location="  ", cause=cause, evidence=evidence)
    result = af.analyze("log", client=fake_client(json.dumps(report)))
    assert result.ok is True
    assert result.report["fix_location"].startswith(expected)


def test_given_fix_location_is_kept():
    result = af.analyze("log", client=fake_client(json.dumps(REPORT)))
    assert result.report["fix_location"] == REPORT["fix_location"]


# --- 재현 명령 정리 (#54) ----------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        # #27 처럼 명령 뒤에 설명이 붙은 경우
        (
            "pip install fastapi==0.1210.0 (존재하지 않는 버전이라 설치 실패)",
            "pip install fastapi==0.1210.0",
        ),
        ("docker build -t snip-local . 로 이미지를 다시 만든다", "docker build -t snip-local ."),
        ("python -m pytest -q  # 전체 테스트", "python -m pytest -q"),
        # 프롬프트 기호와 백틱, 코드 블록
        ("$ python -m pytest tests/test_x.py -q", "python -m pytest tests/test_x.py -q"),
        ("`python -m pytest -q`", "python -m pytest -q"),
        ("```bash\ndocker build -t snip-local .\n```", "docker build -t snip-local ."),
        # 여러 줄이면 첫 명령만
        (
            "# 의존성 설치\npip install -r requirements.txt\npytest",
            "pip install -r requirements.txt",
        ),
        # 따옴표 안의 한글 · # 은 명령의 일부다
        ('python -m pytest -k "한글 이름" -q', 'python -m pytest -k "한글 이름" -q'),
        ("echo 'a # b'", "echo 'a # b'"),
        # 옵션의 값 · 경로 안의 한글은 명령의 일부, 그 뒤의 설명만 자른다
        (
            "python -m pytest tests/test_x.py -k 한글이름 -q",
            "python -m pytest tests/test_x.py -k 한글이름 -q",
        ),
        ("python -m pytest tests/한글.py 를 실행한다", "python -m pytest tests/한글.py"),
        ("python -m pytest --name=값 -q", "python -m pytest --name=값 -q"),
        ("docker build -t snip-local . - 이미지를 다시 만든다", "docker build -t snip-local ."),
        ("", ""),
        (None, ""),
        ("재현 명령을 알 수 없음", ""),
    ],
)
def test_clean_reproduce(raw, expected):
    assert af.clean_reproduce(raw) == expected


def test_analyze_cleans_reproduce():
    report = dict(REPORT, reproduce="$ pip install fastapi==0.1210.0 (없는 버전)")
    result = af.analyze("log", client=fake_client(json.dumps(report)))
    assert result.report["reproduce"] == "pip install fastapi==0.1210.0"


def test_prompt_forbids_ci_image_tags_and_notes():
    assert "이미지 태그" in af.SYSTEM_PROMPT
    assert "설명 · 주석" in af.SYSTEM_PROMPT
