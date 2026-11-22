"""analyze_failure.py 의 결과(JSON)를 Discord webhook 으로 보낸다 (#36).

사용:
    python ci/notify.py analysis.json

- 표준 라이브러리만 쓴다 (분석 컨테이너에 추가 설치 없음).
- 모든 멘션(@everyone, @역할)을 끈다. 로그에 @everyone 이 섞여도 채널 전체 알림이 가지 않는다.
- 429(요청 과다) · 5xx · 연결 오류는 1번 다시 시도한다.
- 보내지 못해도 종료 코드는 0 이다. 빌드 결과(실패)를 바꾸지 않는다.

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
    parser.add_argument("analysis_file", help="analyze_failure.py 가 만든 JSON")
    args = parser.parse_args(argv)

    try:
        analysis = json.loads(Path(args.analysis_file).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        analysis = {"ok": False, "error": f"분석 결과 파일을 읽지 못했습니다: {exc}"}

    webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "")
    if not webhook_url:
        print("DISCORD_WEBHOOK_URL 이 없어 보고를 건너뜁니다", file=sys.stderr)
        return 0
    try:
        send(webhook_url, build_embed(analysis), opener=opener)
    except NotifyError as exc:
        print(f"Discord 보고 실패: {exc}", file=sys.stderr)
        return 0
    print("Discord 로 실패 분석을 보냈습니다")
    return 0


if __name__ == "__main__":
    sys.exit(main())
