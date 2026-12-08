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


# --- Discord 서식 이스케이프 (#51) --------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("test_invalid_custom_code_400", r"test\_invalid\_custom\_code\_400"),
        ("Url.__table__", r"Url.\_\_table\_\_"),
        ("a*b ~~c~~ ||e||", r"a\*b \~\~c\~\~ \|\|e\|\|"),
        # 백틱으로 감싼 인라인 코드는 그대로, 그 밖만 이스케이프 (#32 보고)
        (
            "Dockerfile 17행 `RUN pip install -r requirements.txt` 단계",
            "Dockerfile 17행 `RUN pip install -r requirements.txt` 단계",
        ),
        ("`Url.__table__` 와 Url.__table__", r"`Url.__table__` 와 Url.\_\_table\_\_"),
        # 짝이 없는 백틱은 글자로
        ("a ` b_c", r"a \` b\_c"),
        ("`a`_`b`", r"`a`\_`b`"),
        ("C:\\path", "C:\\\\path"),
        (
            "> 인용\n# 제목\n- 목록\n중간의 > # - 는 그대로",
            "\\> 인용\n\\# 제목\n\\- 목록\n중간의 > # - 는 그대로",
        ),
        ("한글만 있는 문장", "한글만 있는 문장"),
        # 가려진 링크([글자](주소))로 바뀌지 않게 한다
        ("[여기를 클릭](https://example.com)", "\\[여기를 클릭](https://example.com)"),
        ('data["items"]', 'data\\["items"]'),
    ],
)
def test_escape_md(raw, expected):
    assert notify.escape_md(raw) == expected


def test_model_text_is_escaped_but_code_blocks_are_not():
    report = dict(
        ANALYSIS["report"],
        summary="test_invalid_custom_code_400 실패",
        cause="Url.__table__ 의 길이가 다르다",
        fix_location="tests/test_link_request.py::test_invalid_custom_code_400",
        reproduce="python -m pytest tests/test_link_request.py::test_invalid_custom_code_400 -q",
        evidence=["E  assert Url.__table__.c.code.type.length == 16"],
    )
    embed = notify.build_embed(dict(ANALYSIS, report=report), ENV)
    values = {f["name"]: f["value"] for f in embed["fields"]}

    assert embed["description"].startswith(r"**test\_invalid\_custom\_code\_400 실패**")
    assert r"Url.\_\_table\_\_" in embed["description"]
    assert values["수정 위치"] == r"tests/test\_link\_request.py::test\_invalid\_custom\_code\_400"
    # 코드 블록 안은 서식이 적용되지 않으므로 원문 그대로 둔다 (복사해 실행할 수 있어야 함)
    assert "test_invalid_custom_code_400 -q" in values["재현 명령"]
    assert "Url.__table__" in values["근거 (로그)"]


def test_branch_with_underscore_is_escaped():
    embed = notify.build_embed(ANALYSIS, dict(ENV, CI_BRANCH="fix/51_ci"))
    values = {f["name"]: f["value"] for f in embed["fields"]}
    assert values["브랜치 · 커밋"] == r"fix/51\_ci · 7de8613"


# --- Build · Test 통과 뒤 단계 실패 알림 (#139) -------------------------------

DEPLOY_LOG = "\n".join(
    [f"line {i}" for i in range(1, 81)]
    + [
        'psycopg2.errors.NotNullViolation: column "is_public" of relation "urls"'
        " contains null values",
        "ANTHROPIC_API_KEY=sk-ant-abcdefghijklmnop",
        "ssh: connect to host deploy@10.0.0.5 port 22: Connection refused",
        "롤아웃 실패. 이전 ReplicaSet 으로 되돌립니다 (기존 Pod 는 계속 서비스 중).",
    ]
)


def test_stage_embed_shows_stage_and_log_tail():
    embed = notify.build_stage_embed("Deploy", DEPLOY_LOG, ENV)
    assert embed["title"] == "Deploy 단계 실패: snip-backend-dev #42"
    assert embed["url"] == ENV["BUILD_URL"]
    assert embed["color"] == notify.COLOR_STAGE_FAILURE
    desc = embed["description"]
    assert "AI 분석 대상이 아닙니다" in desc
    assert "로그 끝 50줄" in desc
    assert "롤아웃 실패" in desc and "NotNullViolation" in desc
    # 끝 50줄만: 앞쪽 줄은 빠진다
    assert "line 34\n" not in desc and "line 35\n" in desc
    assert desc.endswith("\n```")
    names = [f["name"] for f in embed["fields"]]
    assert names == ["실패 단계", "브랜치 · 커밋"]


def test_stage_embed_redacts_secrets_and_server_address():
    env = {
        **ENV,
        "REMOTE": "deploy@10.0.0.5",
        "REMOTE_HOST": "10.0.0.5",
        "CI_REDACT_ENV": "REMOTE,REMOTE_HOST",
    }
    desc = notify.build_stage_embed("Deploy", DEPLOY_LOG, env)["description"]
    assert "sk-ant-abcdefghijklmnop" not in desc
    assert "10.0.0.5" not in desc and "deploy@" not in desc
    assert "[REDACTED]" in desc


def test_stage_embed_without_log():
    embed = notify.build_stage_embed("Push", None, ENV)
    assert embed["title"].startswith("Push 단계 실패")
    assert "로그 파일을 남기지 않습니다" in embed["description"]
    assert "```" not in embed["description"]


def test_stage_embed_keeps_end_of_long_log_within_limits():
    long_log = "\n".join("x" * 300 + f" {i}" for i in range(50)) + "\nLAST LINE ``` here"
    embed = notify.build_stage_embed("Deploy", long_log, ENV)
    desc = embed["description"]
    assert len(desc) <= notify.DESCRIPTION_MAX
    assert notify._embed_size(embed) <= notify.EMBED_TOTAL_MAX
    # 앞을 자르고 마지막 줄(실패 원인)은 남긴다. 코드 블록은 깨지지 않는다
    assert "LAST LINE ''' here" in desc
    assert desc.count("```") == 2


def test_main_stage_mode_sends_without_analysis(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    log = tmp_path / "deploy.log"
    log.write_text(DEPLOY_LOG, encoding="utf-8")
    opener = FakeOpener(204)
    assert notify.main(["--stage", "Deploy", "--log", str(log)], opener=opener) == 0
    assert "Deploy 단계 실패를 알렸습니다" in capsys.readouterr().out
    sent = json.loads(opener.requests[0].data)
    assert sent["embeds"][0]["title"].startswith("Deploy 단계 실패")
    assert sent["allowed_mentions"] == {"parse": []}


def test_main_stage_mode_missing_log_still_sends(tmp_path, monkeypatch):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    opener = FakeOpener(204)
    missing = str(tmp_path / "nope.log")
    assert notify.main(["--stage", "Push", "--log", missing], opener=opener) == 0
    sent = json.loads(opener.requests[0].data)
    assert "로그 파일을 남기지 않습니다" in sent["embeds"][0]["description"]


def test_poll_embed_asks_to_check_webhook():
    embed = notify.build_poll_embed(ENV)
    assert embed["title"] == "웹훅 대신 폴링으로 빌드 시작: snip-backend-dev #42"
    assert embed["url"] == ENV["BUILD_URL"]
    assert embed["color"] == notify.COLOR_POLL_TRIGGER
    assert "Recent Deliveries" in embed["description"]
    assert embed["fields"] == [{"name": "브랜치 · 커밋", "value": "demo/fail · 7de8613"}]


def test_poll_embed_without_build_info():
    embed = notify.build_poll_embed({})
    assert embed["title"].endswith("jenkins #?")
    assert "url" not in embed and "fields" not in embed


def test_main_poll_trigger_mode_sends(monkeypatch, capsys):
    monkeypatch.setenv("DISCORD_WEBHOOK_URL", WEBHOOK)
    opener = FakeOpener(204)
    assert notify.main(["--poll-trigger"], opener=opener) == 0
    assert "폴링 시작" in capsys.readouterr().out
    sent = json.loads(opener.requests[0].data)
    assert sent["embeds"][0]["title"].startswith("웹훅 대신 폴링으로 빌드 시작")
    assert sent["allowed_mentions"] == {"parse": []}


def test_main_requires_analysis_file_or_stage():
    with pytest.raises(SystemExit):
        notify.main([])
