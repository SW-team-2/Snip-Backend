"""analyze_failure.py 의 결과(JSON)를 Discord webhook 으로 보낸다 (#36).

사용:
    python ci/notify.py analysis.json
    python ci/notify.py --stage Deploy --log deploy.log   # Build · Test 통과 뒤 단계 실패 (#139)
    python ci/notify.py --poll-trigger                    # 웹훅 대신 폴링으로 빌드 시작 (#148)

- 표준 라이브러리만 쓴다 (분석 컨테이너에 추가 설치 없음).
- 모든 멘션(@everyone, @역할)을 끈다. 로그에 @everyone 이 섞여도 채널 전체 알림이 가지 않는다.
- 429(요청 과다) · 5xx · 연결 오류는 1번 다시 시도한다.
- 보내지 못해도 종료 코드는 0 이다. 빌드 결과(실패)를 바꾸지 않는다.
- --stage 모드는 AI 분석 없이 실패 단계와 로그 끝부분만 보낸다 (#139).
  Build · Test 통과 뒤 실패는 AI 분석 대상이 아니다 (#36 설계).
  그래도 사람은 알아야 하므로 알림만 보낸다.
- --poll-trigger 모드는 빌드가 GitHub 웹훅이 아니라 pollSCM 으로 시작됐음을 알린다 (#148).
  웹훅이 끊겨도 폴링이 빌드를 돌리지만, 웹훅 고장은 그대로 남으므로 사람에게 알린다.

환경변수
- DISCORD_WEBHOOK_URL (필수) Jenkins Credentials 'discord-ci-webhook' 에서 주입
- JOB_NAME, BUILD_NUMBER, BUILD_URL, CI_BRANCH, GIT_COMMIT (선택) 메시지에 표시
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from pathlib import Path
from typing import Any

# Discord Embed 제한 (https://discord.com/developers/docs/resources/message#embed-object-embed-limits)
TITLE_MAX = 256
DESCRIPTION_MAX = 4096
FIELD_VALUE_MAX = 1024
FOOTER_MAX = 2048
EMBED_TOTAL_MAX = 6000

COLOR_FAILURE = 0xE5534B
COLOR_NO_ANALYSIS = 0x9E9E9E
COLOR_STAGE_FAILURE = 0xE8912D
COLOR_POLL_TRIGGER = 0xF2C94C
STAGE_LOG_LINES = 50
NO_MENTIONS = {"parse": []}
TIMEOUT_SECONDS = 10
MAX_RETRY_WAIT = 5.0

WEBHOOK_PATTERN = re.compile(
    r"^https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\d+/[A-Za-z0-9_\-]+$"
)

CATEGORY_LABELS = {
    "code": "코드",
    "test": "테스트",
    "dependency": "의존성",
    "build_config": "빌드 설정",
    "infra": "인프라",
    "unknown": "알 수 없음",
}
CONFIDENCE_LABELS = {"high": "높음", "medium": "보통", "low": "낮음"}


class NotifyError(Exception):
    """Discord 로 보내지 못함."""


def _cut(text: str, limit: int) -> str:
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


# [ 를 막으면 [글자](주소) 가 가려진 링크로 바뀌지 않는다
_MD_INLINE = re.compile(r"([\\*_~`|\[])")
_MD_LINE_START = re.compile(r"(?m)^(\s*)(>|#|-\s)")
_INLINE_CODE = re.compile(r"(`[^`\n]+`)")


def escape_md(text: str) -> str:
    """모델이 쓴 문장이 Discord 마크다운으로 해석되지 않게 한다 (#51).

    test_invalid_custom_code_400 의 _ 가 기울임으로, Url.__table__ 의 __ 가 밑줄로 바뀌던 문제.
    모델이 `...` 로 감싼 인라인 코드는 그대로 둔다. 코드 안에서는 서식이 적용되지 않으므로
    이스케이프하면 오히려 백틱이 글자로 보인다.
    코드 블록(재현 명령 · 근거)에는 쓰지 않는다.
    """
    parts = _INLINE_CODE.split(text)
    # split 결과에서 홀수 번째가 인라인 코드다
    text = "".join(p if i % 2 else _MD_INLINE.sub(r"\\\1", p) for i, p in enumerate(parts))
    # 인라인 코드는 줄을 넘지 않고 백틱으로 시작하므로 줄 맨 앞 처리와 겹치지 않는다
    return _MD_LINE_START.sub(r"\1\\\2", text)


def _code(text: str, limit: int = FIELD_VALUE_MAX) -> str:
    # 코드 블록 안에서 ``` 가 나오면 블록이 깨지므로 바꿔 둔다
    body = text.replace("```", "'''").strip()
    return "```\n" + _cut(body, limit - 8) + "\n```"


def build_embed(analysis: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
    env = os.environ if env is None else env
    job = env.get("JOB_NAME", "jenkins")
    build = env.get("BUILD_NUMBER", "?")
    branch = env.get("CI_BRANCH", "")
    commit = env.get("GIT_COMMIT", "")[:7]
    build_url = env.get("BUILD_URL", "")

    report = analysis.get("report") if analysis.get("ok") else None
    embed: dict[str, Any] = {"title": _cut(f"빌드 실패: {job} #{build}", TITLE_MAX)}
    if build_url.startswith(("http://", "https://")):
        embed["url"] = build_url

    fields: list[dict[str, Any]] = []
    if report:
        embed["color"] = COLOR_FAILURE
        summary = report.get("summary", "")
        cause = report.get("cause", "")
        embed["description"] = _cut(
            f"**{escape_md(summary)}**\n\n{escape_md(cause)}", DESCRIPTION_MAX
        )
        fields += [
            {
                "name": "실패 단계",
                "value": _cut(escape_md(report.get("failed_stage") or "-"), 100),
                "inline": True,
            },
            {
                "name": "분류",
                "value": CATEGORY_LABELS.get(report.get("category", ""), "알 수 없음"),
                "inline": True,
            },
            {
                "name": "신뢰도",
                "value": CONFIDENCE_LABELS.get(report.get("confidence", ""), "-"),
                "inline": True,
            },
            {
                "name": "수정 위치",
                "value": _cut(escape_md(report.get("fix_location") or "-"), FIELD_VALUE_MAX),
            },
        ]
        if report.get("reproduce"):
            fields.append({"name": "재현 명령", "value": _code(report["reproduce"])})
        evidence = [e for e in report.get("evidence", []) if e]
        if evidence:
            fields.append({"name": "근거 (로그)", "value": _code("\n".join(evidence))})
    else:
        embed["color"] = COLOR_NO_ANALYSIS
        error = analysis.get("error") or "알 수 없는 오류"
        embed["description"] = _cut(
            f"AI 실패 분석을 하지 못했습니다.\n{error}\n\nJenkins 콘솔 로그를 직접 확인해 주세요.",
            DESCRIPTION_MAX,
        )

    where = " · ".join(x for x in (branch, commit) if x)
    if where:
        fields.append({"name": "브랜치 · 커밋", "value": _cut(escape_md(where), 200)})
    embed["fields"] = fields

    usage = analysis.get("usage") or {}
    if analysis.get("model"):
        embed["footer"] = {
            "text": _cut(
                f"Claude {analysis['model']} · 입력 {usage.get('input_tokens', 0)} / 출력 "
                f"{usage.get('output_tokens', 0)} 토큰 · {analysis.get('elapsed_seconds', 0)}초 · "
                "AI 분석은 참고용입니다",
                FOOTER_MAX,
            )
        }
    return _fit_total(embed)


def build_stage_embed(
    stage: str, log_text: str | None, env: dict[str, str] | None = None
) -> dict[str, Any]:
    """Build · Test 를 통과한 뒤 단계(SonarQube · Push · Deploy 등)의 실패 알림 (#139).

    AI 분석 없이 실패 단계와 로그 끝 STAGE_LOG_LINES 줄만 보낸다.
    로그는 Jenkins 콘솔과 달리 Credentials 마스킹이 안 되어 있으므로 비밀값을 가린다.
    """
    env = os.environ if env is None else env
    # 표준 라이브러리만 쓰는 함수들이다 (anthropic 은 analyze_failure 안에서 필요할 때만 import)
    from analyze_failure import redact, tail_lines

    build = env.get("BUILD_NUMBER", "?")
    branch = env.get("CI_BRANCH", "")
    commit = env.get("GIT_COMMIT", "")[:7]
    build_url = env.get("BUILD_URL", "")
    stage = (stage or "").strip() or "알 수 없음"

    embed: dict[str, Any] = {
        "title": _cut(f"{stage} 단계 실패: {env.get('JOB_NAME', 'jenkins')} #{build}", TITLE_MAX),
        "color": COLOR_STAGE_FAILURE,
    }
    if build_url.startswith(("http://", "https://")):
        embed["url"] = build_url

    head = (
        f"Build · Test 는 통과했고 **{escape_md(stage)}** 단계에서 실패했습니다.\n"
        "Build · Test 이후 실패는 AI 분석 대상이 아닙니다. Jenkins 콘솔 로그를 확인해 주세요."
    )
    tail = tail_lines(redact(log_text, env), STAGE_LOG_LINES) if log_text else ""
    if tail:
        tail = tail.replace("```", "'''")
        title = f"\n\n**로그 끝 {STAGE_LOG_LINES}줄**\n```\n"
        closing = "\n```"
        # 필드 · 제목 몫을 남겨 둔다 (전체 6000자 제한)
        room = DESCRIPTION_MAX - len(head) - len(title) - len(closing) - 200
        if len(tail) > room:
            # 끝부분(실패 원인)이 중요하므로 앞을 자른다
            tail = "…" + tail[-(room - 1) :]
        embed["description"] = f"{head}{title}{tail}{closing}"
    else:
        embed["description"] = f"{head}\n\n(이 단계는 로그 파일을 남기지 않습니다)"

    fields = [{"name": "실패 단계", "value": _cut(escape_md(stage), 100), "inline": True}]
    where = " · ".join(x for x in (branch, commit) if x)
    if where:
        fields.append({"name": "브랜치 · 커밋", "value": _cut(escape_md(where), 200)})
    embed["fields"] = fields
    return _fit_total(embed)


def build_poll_embed(env: dict[str, str] | None = None) -> dict[str, Any]:
    """빌드가 GitHub 웹훅이 아니라 pollSCM 으로 시작됐다는 알림 (#148).

    빌드는 정상 진행 중이다. 웹훅이 push 를 전달하지 못했다는 신호이므로 점검을 요청한다.
    """
    env = os.environ if env is None else env
    build = env.get("BUILD_NUMBER", "?")
    branch = env.get("CI_BRANCH", "")
    commit = env.get("GIT_COMMIT", "")[:7]
    build_url = env.get("BUILD_URL", "")

    embed: dict[str, Any] = {
        "title": _cut(
            f"웹훅 대신 폴링으로 빌드 시작: {env.get('JOB_NAME', 'jenkins')} #{build}", TITLE_MAX
        ),
        "color": COLOR_POLL_TRIGGER,
        "description": (
            "GitHub 웹훅이 이 push 를 Jenkins 에 전달하지 못해 **주기 폴링(pollSCM)** 으로 빌드를 시작했습니다.\n"
            "빌드는 그대로 진행됩니다. 웹훅이 끊긴 상태일 수 있으니 GitHub 레포 "
            "Settings → Webhooks → Recent Deliveries 를 확인해 주세요."
        ),
    }
    if build_url.startswith(("http://", "https://")):
        embed["url"] = build_url
    where = " · ".join(x for x in (branch, commit) if x)
    if where:
        embed["fields"] = [{"name": "브랜치 · 커밋", "value": _cut(escape_md(where), 200)}]
    return _fit_total(embed)


def _embed_size(embed: dict[str, Any]) -> int:
    size = len(embed.get("title", "")) + len(embed.get("description", ""))
    size += len(embed.get("footer", {}).get("text", ""))
    size += sum(len(f["name"]) + len(f["value"]) for f in embed.get("fields", []))
    return size


def _fit_total(embed: dict[str, Any]) -> dict[str, Any]:
    """전체 글자 수가 6000 을 넘으면 설명을 줄인다."""
    over = _embed_size(embed) - EMBED_TOTAL_MAX
    if over > 0 and embed.get("description"):
        embed["description"] = _cut(
            embed["description"], max(len(embed["description"]) - over, 100)
        )
    return embed


Opener = Callable[[urllib.request.Request, float], Any]


def _default_opener(request: urllib.request.Request, timeout: float) -> Any:
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 (주소는 아래에서 검사)


def send(
    webhook_url: str,
    embed: dict[str, Any],
    *,
    opener: Opener = _default_opener,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    if not WEBHOOK_PATTERN.match(webhook_url):
        raise NotifyError("DISCORD_WEBHOOK_URL 이 Discord webhook 주소 형식이 아닙니다")
    body = json.dumps({"embeds": [embed], "allowed_mentions": NO_MENTIONS}).encode("utf-8")
    url = webhook_url + "?wait=true"

    for attempt in range(2):
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", "User-Agent": "snip-ci-notify/1.0"},
        )
        try:
            with opener(request, TIMEOUT_SECONDS) as response:
                if 200 <= response.status < 300:
                    return
                raise NotifyError(f"Discord 응답 {response.status}")
        except urllib.error.HTTPError as exc:
            retryable = exc.code == 429 or exc.code >= 500
            if not retryable or attempt == 1:
                raise NotifyError(f"Discord 응답 {exc.code}") from exc
            sleep(min(_retry_after(exc), MAX_RETRY_WAIT))
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            if attempt == 1:
                raise NotifyError(f"Discord 연결 실패: {exc}") from exc
            sleep(1.0)


def _retry_after(exc: urllib.error.HTTPError) -> float:
    try:
        return float(json.loads(exc.read().decode("utf-8")).get("retry_after", 1.0))
    except Exception:
        return 1.0


def main(argv: list[str] | None = None, *, opener: Opener = _default_opener) -> int:
    parser = argparse.ArgumentParser(description="CI 실패 분석 결과를 Discord 로 보낸다")
    parser.add_argument("analysis_file", nargs="?", help="analyze_failure.py 가 만든 JSON")
    parser.add_argument("--stage", help="AI 분석 없이 보낼 실패 단계 이름 (#139)")
    parser.add_argument("--log", help="--stage 와 함께: 끝부분을 보낼 로그 파일 (없어도 됨)")
    parser.add_argument(
        "--poll-trigger", action="store_true", help="웹훅 대신 폴링으로 빌드가 시작됐음을 알린다 (#148)"
    )
    args = parser.parse_args(argv)
    if not args.stage and not args.analysis_file and not args.poll_trigger:
        parser.error("analysis_file, --stage 또는 --poll-trigger 가 필요합니다")

    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "")
    if not webhook_url:
        print("DISCORD_WEBHOOK_URL 이 없어 보고를 건너뜁니다", file=sys.stderr)
        return 0

    if args.poll_trigger:
        embed = build_poll_embed()
        done = "Discord 로 폴링 시작(웹훅 미전달)을 알렸습니다"
    elif args.stage:
        log_text = None
        if args.log:
            try:
                log_text = Path(args.log).read_text(encoding="utf-8", errors="replace")
            except OSError:
                log_text = None
        embed = build_stage_embed(args.stage, log_text)
        done = f"Discord 로 {args.stage} 단계 실패를 알렸습니다"
    else:
        try:
            analysis = json.loads(Path(args.analysis_file).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            analysis = {"ok": False, "error": f"분석 결과 파일을 읽지 못했습니다: {exc}"}
        embed = build_embed(analysis)
        done = "Discord 로 실패 분석을 보냈습니다"

    try:
        send(webhook_url, embed, opener=opener)
    except NotifyError as exc:
        print(f"Discord 보고 실패: {exc}", file=sys.stderr)
        return 0
    print(done)
    return 0


if __name__ == "__main__":
    sys.exit(main())
