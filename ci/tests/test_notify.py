import io
import json
import urllib.error

import notify
import pytest

WEBHOOK = "https://discord.com/api/webhooks/123456/abc_DEF-ghi"
ENV = {
    "JOB_NAME": "snip-backend-dev",
    "BUILD_NUMBER": "42",
    "BUILD_URL": "http://jenkins:8080/job/snip-backend-dev/42/",
    "CI_BRANCH": "demo/fail",
    "GIT_COMMIT": "7de8613abcdef",
}
ANALYSIS = {
    "ok": True,
    "model": "claude-sonnet-5-5",
    "usage": {"input_tokens": 1200, "output_tokens": 300},
    "elapsed_seconds": 4.2,
    "report": {
        "failed_stage": "Test",
        "category": "test",
        "summary": "테스트 실패",
        "cause": "기대값 10, 실제값 16",
        "evidence": ["E  assert 16 == 10"],
        "fix_location": "app/schemas/link.py",
        "reproduce": "python -m pytest tests/test_link_request.py -q",
        "confidence": "high",
    },
}


class FakeResponse:
    def __init__(self, status=200):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class FakeOpener:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return FakeResponse(outcome)


def http_error(code, body=b"{}"):
    return urllib.error.HTTPError(WEBHOOK, code, "err", {}, io.BytesIO(body))


# --- Embed ------------------------------------------------------------------


def test_build_embed_with_report():
    embed = notify.build_embed(ANALYSIS, ENV)
    assert embed["title"] == "빌드 실패: snip-backend-dev #42"
    assert embed["url"] == ENV["BUILD_URL"]
    assert embed["color"] == notify.COLOR_FAILURE
    names = [f["name"] for f in embed["fields"]]
    assert names == [
        "실패 단계",
        "분류",
        "신뢰도",
        "수정 위치",
        "재현 명령",
        "근거 (로그)",
        "브랜치 · 커밋",
    ]
    values = {f["name"]: f["value"] for f in embed["fields"]}
    assert values["분류"] == "테스트"
    assert values["브랜치 · 커밋"] == "demo/fail · 7de8613"
    assert "claude-sonnet-5-5" in embed["footer"]["text"]


def test_build_embed_without_analysis():
    embed = notify.build_embed({"ok": False, "error": "Claude API 호출 실패"}, ENV)
    assert embed["color"] == notify.COLOR_NO_ANALYSIS
    assert "Claude API 호출 실패" in embed["description"]
    assert [f["name"] for f in embed["fields"]] == ["브랜치 · 커밋"]


def test_build_embed_respects_discord_limits():
    long = dict(ANALYSIS)
    long["report"] = dict(
        ANALYSIS["report"],
        cause="가" * 9000,
        fix_location="나" * 3000,
        evidence=["다" * 2000, "```"],
        reproduce="라" * 2000,
    )
    embed = notify.build_embed(long, ENV)
    assert len(embed["description"]) <= notify.DESCRIPTION_MAX
    assert all(len(f["value"]) <= notify.FIELD_VALUE_MAX for f in embed["fields"])
    assert notify._embed_size(embed) <= notify.EMBED_TOTAL_MAX
    evidence = next(f["value"] for f in embed["fields"] if f["name"] == "근거 (로그)")
    assert evidence.count("```") == 2  # 로그 속 ``` 가 코드 블록을 깨지 않는다


def test_build_embed_skips_non_http_build_url():
    embed = notify.build_embed(ANALYSIS, dict(ENV, BUILD_URL="javascript:alert(1)"))
    assert "url" not in embed


# --- 전송 -------------------------------------------------------------------


def test_send_posts_embed_without_mentions():
    opener = FakeOpener(200)
    notify.send(WEBHOOK, {"title": "t"}, opener=opener)
    request = opener.requests[0]
    assert request.full_url == WEBHOOK + "?wait=true"
    body = json.loads(request.data)
    assert body["allowed_mentions"] == {"parse": []}
    assert body["embeds"] == [{"title": "t"}]


def test_send_retries_once_on_rate_limit():
    waits = []
    opener = FakeOpener(http_error(429, b'{"retry_after": 0.5}'), 204)
    notify.send(WEBHOOK, {"title": "t"}, opener=opener, sleep=waits.append)
    assert len(opener.requests) == 2
    assert waits == [0.5]


def test_send_does_not_retry_client_errors():
    opener = FakeOpener(http_error(400))
    with pytest.raises(notify.NotifyError, match="400"):
        notify.send(WEBHOOK, {"title": "t"}, opener=opener, sleep=lambda s: None)
    assert len(opener.requests) == 1


@pytest.mark.parametrize(
    "url",
    ["http://discord.com/api/webhooks/1/a", "https://evil.example/api/webhooks/1/a", ""],
)
def test_send_rejects_non_discord_urls(url):
    with pytest.raises(notify.NotifyError, match="형식"):
        notify.send(url, {"title": "t"}, opener=FakeOpener(200))


# --- main -------------------------------------------------------------------


def test_main_without_webhook_skips(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    path = tmp_path / "analysis.json"
    path.write_text(json.dumps(ANALYSIS), encoding="utf-8")
    assert notify.main([str(path)]) == 0
    assert "건너뜁니다" in capsys.readouterr().err


def test_main_reports_failure_but_exits_zero(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    path = tmp_path / "analysis.json"
    path.write_text("not json", encoding="utf-8")
    opener = FakeOpener(http_error(500), http_error(500))
    assert notify.main([str(path)], opener=opener) == 0
    assert "Discord 보고 실패" in capsys.readouterr().err
    sent = json.loads(opener.requests[0].data)
    assert "분석 결과 파일" in sent["embeds"][0]["description"]
