"""Jenkins 빌드·테스트 실패 로그를 Claude API 로 분석한다 (#36).

사용:
    python ci/analyze_failure.py ci.log --junit junit.xml --out analysis.json

- pytest 의 junit XML 이 있고 실패·오류가 들어 있으면, 실패한 테스트마다 이름·메시지·traceback 을
  골라 보내고 로그는 끝 40줄만 붙인다. 실패 테스트가 많아도 앞쪽 원인이 잘리지 않는다.
- junit XML 이 없거나 실패가 없으면(Build 실패, OOM 으로 pytest 가 죽은 경우 등)
  로그 마지막 N줄(기본 200줄)을 보낸다.
- 보내기 전에 비밀값으로 보이는 문자열을 가린다.
- 결과는 JSON 파일로 남긴다. notify.py 가 이 파일을 읽어 Discord 로 보낸다.
- 분석에 실패해도 종료 코드는 0 이다. 빌드 결과(실패)는 Jenkins 가 정하고,
  보고에는 "분석 실패" 를 남긴다.

환경변수
- ANTHROPIC_API_KEY  (필수) Jenkins Credentials 'anthropic-api-key' 에서 주입
- CI_ANALYSIS_MODEL  (선택) 기본 claude-sonnet-5-5
- CI_REDACT_ENV      (선택) 값을 로그에서 가릴 환경변수 이름, 쉼표로 구분 (예: API_URL)
- JOB_NAME, BUILD_NUMBER, CI_BRANCH, GIT_COMMIT, CI_FAILED_STAGE (선택) 분석 문맥
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_MODEL = "claude-sonnet-5-5"
DEFAULT_TAIL_LINES = 200
MAX_LOG_CHARS = 30_000  # 200줄이라도 한 줄이 아주 길 수 있어 글자 수도 제한한다
# junit XML 을 쓸 때의 한도. 실패 테스트마다 traceback 끝부분만 남긴다
# (pytest 는 assert 줄과 파일:줄 번호를 traceback 끝에 찍는다).
JUNIT_TAIL_LINES = 40  # 함께 붙이는 로그 끝부분 (pytest 요약, 종료 코드·OOM 줄)
MAX_JUNIT_CASES = 10  # 넘는 실패는 이름만 나열한다
MAX_CASE_LINES = 60
MAX_CASE_CHARS = 4_000
MAX_TOKENS = 2_048
API_TIMEOUT_SECONDS = 90

CATEGORIES = ["code", "test", "dependency", "build_config", "infra", "unknown"]
CONFIDENCES = ["high", "medium", "low"]

# 구조화 출력(JSON) 형식. notify.py 의 Discord Embed 필드와 1:1 로 대응한다.
REPORT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "failed_stage",
        "category",
        "summary",
        "cause",
        "evidence",
        "fix_location",
        "reproduce",
        "confidence",
    ],
    "properties": {
        "failed_stage": {"type": "string", "description": "실패한 단계 (Build, Test 등)"},
        "category": {"type": "string", "enum": CATEGORIES},
        "summary": {"type": "string", "description": "한 줄 요약"},
        "cause": {"type": "string", "description": "추정 원인 (2~4문장)"},
        "evidence": {
            "type": "array",
            "items": {"type": "string"},
            "description": "근거가 되는 로그 줄 원문 (최대 3개)",
        },
        "fix_location": {"type": "string", "description": "수정할 파일·함수·설정 위치"},
        "reproduce": {"type": "string", "description": "로컬에서 재현하는 명령"},
        "confidence": {"type": "string", "enum": CONFIDENCES},
    },
}

SYSTEM_PROMPT = """너는 CI 빌드 실패 분석기다.
Jenkins 파이프라인(Build → Test → SonarQube → Push → Deploy)이 실패했고,
Build·Test 단계 출력의 마지막 부분을 받는다.
pytest 결과(junit XML)가 있으면 실패한 테스트마다 이름·메시지·traceback 을 정리한 내용과
로그 끝부분을 함께 받는다. 이때는 실패 테스트별 메시지·traceback 을 가장 중요한 근거로 쓴다.
Build 는 docker build, Test 는 pytest(백엔드) 또는 Playwright E2E(프론트엔드)다.

규칙
- 로그에 있는 내용만 근거로 판단한다. 로그에 없는 내용은 추측이라고 밝히고 confidence 를 낮춘다.
- 코드·테스트 문제(code, test)와 인프라 문제(infra)를 구분한다.
  인프라는 docker 데몬, 네트워크, 디스크, 인증·토큰, 레지스트리 문제다.
  의존성 설치 실패는 dependency, Dockerfile·설정 파일 문제는 build_config 다.
- 테스트가 실패했으면 실패한 테스트 이름, 기대값과 실제값을 cause 에 적는다.
- evidence 에는 로그 원문을 그대로 최대 3줄 옮긴다. 가려진 값([REDACTED...])은 복원하지 않는다.
- fix_location 은 반드시 채운다. 파일 경로와 함수·상수·테스트 이름처럼 바로 찾아갈 수 있게 적는다.
  cause 에 파일 경로를 적었다면 그 경로를 fix_location 에도 적는다.
  모르면 "로그로는 알 수 없음" 이라고 적는다.
- reproduce 는 저장소 루트에서 그대로 복사해 실행할 명령 한 줄만 적는다.
  설명 · 주석 · 여러 명령을 넣지 않는다. 설명은 cause 에 쓴다.
  CI 가 만든 이미지 태그(예: hjkim18/snip-backend:dev-12)는 레지스트리에 없을 수 있으니 쓰지 않고,
  로컬에서 빌드하는 명령을 쓴다.
  Test 실패 예: python -m pytest tests/test_x.py::test_y -q
  Build 실패 예: docker build -t snip-local .
- 테스트의 기대값을 바꿔 통과시키라는 제안은 하지 않는다.
- 답은 한국어로, 주어진 JSON 형식으로만 한다."""

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
# fix_location 이 비었을 때 cause · evidence 에서 찾을 파일 경로 (예: app/schemas/link.py)
_PATH = re.compile(
    r"(?<![\w/.-])((?:[\w.-]+/)+[\w.-]+\.(?:py|ts|tsx|js|jsx|json|ya?ml|toml|cfg|ini|txt))"
)
UNKNOWN_LOCATION = "로그로는 알 수 없음"

# 비밀값으로 보이는 문자열. 로그 파일은 Jenkins 콘솔과 달리 Credentials 마스킹이 적용되지 않는다.
_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}"), "[REDACTED_ANTHROPIC_KEY]"),
    (
        re.compile(r"https://(?:ptb\.|canary\.)?discord(?:app)?\.com/api/webhooks/\S+"),
        "[REDACTED_DISCORD_WEBHOOK]",
    ),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"), "[REDACTED_GITHUB_TOKEN]"),
    (re.compile(r"(?i)(authorization:\s*(?:bearer|basic|bot)\s+)\S+"), r"\1[REDACTED]"),
    (re.compile(r"\bdckr_pat_[A-Za-z0-9_\-]{20,}"), "[REDACTED_DOCKERHUB_TOKEN]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]"),
    # 이름에 password · secret · token · api_key 가 들어간 변수의 값.
    # POSTGRES_PASSWORD=..., SECRET_KEY=..., MY_API_TOKEN: ... 처럼
    # 앞뒤에 다른 단어가 붙어도 가린다.
    # 뒤에는 _로 이어지는 단어만 허용해, max_tokens=1024 같은 값은 그대로 둔다.
    (
        re.compile(
            r"(?i)(\w*(?:password|passwd|secret|token|api[_-]?key|hash_salt)(?:_\w+)?"
            r"[\"']?\s*[=:]\s*)\S+"
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"://([^:/\s@]+):([^@\s/]+)@"), r"://\1:[REDACTED]@"),
]
DEFAULT_REDACT_ENV = ("ANTHROPIC_API_KEY", "DISCORD_WEBHOOK_URL")
MIN_SECRET_LENGTH = 6  # 너무 짧은 값까지 가리면 로그가 망가진다


@dataclass
class Usage:
    input_tokens: int = 0
    output_tokens: int = 0


@dataclass
class AnalysisResult:
    ok: bool
    report: dict[str, Any] | None = None
    error: str | None = None
    model: str | None = None
    usage: Usage = field(default_factory=Usage)
    elapsed_seconds: float = 0.0
    log_lines: int = 0
    input_source: str = "log"  # "junit": junit XML + 로그 끝부분, "log": 로그 마지막 N줄
    context: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def tail_lines(text: str, n: int = DEFAULT_TAIL_LINES, max_chars: int = MAX_LOG_CHARS) -> str:
    """색상 코드를 지우고 마지막 n줄만 남긴다. 그래도 길면 뒤쪽 max_chars 글자만 남긴다."""
    lines = _ANSI.sub("", text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[-1].strip():
        lines.pop()
    kept = "\n".join(lines[-n:]) if n > 0 else ""
    if len(kept) > max_chars:
        kept = kept[-max_chars:]
    return kept


def _clip_case(text: str) -> str:
    lines = text.strip("\n").split("\n")
    kept = "\n".join(lines[-MAX_CASE_LINES:])
    if len(kept) > MAX_CASE_CHARS:
        kept = kept[-MAX_CASE_CHARS:]
    if len(lines) > MAX_CASE_LINES or len(kept) < len("\n".join(lines)):
        kept = "(앞부분 생략)\n" + kept
    return kept


def junit_summary(xml_text: str) -> str | None:
    """pytest junit XML 에서 실패·오류 테스트만 골라 글로 정리한다.

    읽을 수 없거나 실패·오류가 하나도 없으면 None 을 돌려준다 (호출한 쪽이 로그 방식으로 돌아간다).
    입력은 같은 빌드의 pytest 가 만든 파일이고, ElementTree 는 외부 엔티티를 불러오지 않는다.
    """
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None

    suites = [root] if root.tag == "testsuite" else root.findall("testsuite")
    totals = {k: 0 for k in ("tests", "failures", "errors", "skipped")}
    for suite in suites:
        for key in totals:
            try:
                totals[key] += int(suite.get(key, 0))
            except ValueError:
                pass

    # 같은 테스트 함수(매개변수만 다른 경우)의 실패는 묶는다.
    # 묶지 않으면 매개변수화 테스트 하나가 MAX_JUNIT_CASES 칸을 다 차지해 다른 원인이 밀려난다.
    groups: dict[tuple[str, str], list[tuple[str, str, str, str]]] = {}
    for case in root.iter("testcase"):
        for child in case:
            if child.tag not in ("failure", "error"):
                continue
            classname = case.get("classname", "")
            name = case.get("name", "")
            label = f"{classname}::{name}" if classname else name
            kind = "FAILED" if child.tag == "failure" else "ERROR"
            key = (classname, name.split("[", 1)[0])
            entry = (kind, label, child.get("message", ""), child.text or "")
            groups.setdefault(key, []).append(entry)
            break
    if not groups:
        return None

    out = [
        f"pytest 결과 (junit): 전체 {totals['tests']}, 실패 {totals['failures']}, "
        f"오류 {totals['errors']}, 건너뜀 {totals['skipped']}"
    ]
    grouped = list(groups.values())
    for i, cases in enumerate(grouped[:MAX_JUNIT_CASES], 1):
        kind, label, message, detail = cases[0]
        out.append(f"\n[{i}] {kind} {label}")
        message = message.strip()[:500]
        if message and message.split("\n", 1)[0] not in detail:
            out.append(f"메시지: {message}")
        if detail.strip():
            out.append(_clip_case(detail))
        if len(cases) > 1:
            out.append(f"같은 테스트 함수의 다른 실패 {len(cases) - 1}건:")
            for kind2, label2, message2, _ in cases[1:6]:
                lines2 = [x.strip() for x in message2.strip().split("\n") if x.strip()]
                first = " / ".join(lines2[:2])[:200]
                out.append(f"- {kind2} {label2}" + (f": {first}" if first else ""))
            if len(cases) > 6:
                out.append(f"- 그 밖에 {len(cases) - 6}건")
    rest = [c for cases in grouped[MAX_JUNIT_CASES:] for c in cases]
    if rest:
        out.append(f"\n그 밖의 실패 {len(rest)}건 (이름만):")
        out += [f"- {kind} {label}" for kind, label, _, _ in rest[:50]]
        if len(rest) > 50:
            out.append(f"- 그 밖에 {len(rest) - 50}건")
    return "\n".join(out)


def build_input(
    raw_log: str, junit_xml: str | None = None, *, lines: int = DEFAULT_TAIL_LINES
) -> tuple[str, str]:
    """분석에 보낼 글과 그 종류("junit" 또는 "log")를 돌려준다. 비밀값 가림은 호출한 쪽이 한다."""
    summary = junit_summary(junit_xml) if junit_xml else None
    if summary is None:
        return tail_lines(raw_log, lines), "log"
    tail = tail_lines(raw_log, JUNIT_TAIL_LINES)
    text = f"{summary}\n\n===== 로그 끝부분 ({JUNIT_TAIL_LINES}줄) =====\n{tail}"
    if len(text) > MAX_LOG_CHARS:
        text = text[:MAX_LOG_CHARS]
    return text, "junit"


def redact(text: str, env: dict[str, str] | None = None) -> str:
    """환경변수에 든 비밀값과 비밀값처럼 보이는 문자열을 가린다."""
    env = os.environ if env is None else env
    names = list(DEFAULT_REDACT_ENV)
    names += [n.strip() for n in env.get("CI_REDACT_ENV", "").split(",") if n.strip()]
    # 긴 값부터 바꿔야 한 값이 다른 값의 일부일 때도 깨끗이 가려진다
    values = sorted(
        {env[n] for n in names if len(env.get(n, "")) >= MIN_SECRET_LENGTH}, key=len, reverse=True
    )
    for value in values:
        text = text.replace(value, "[REDACTED]")
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def build_context(env: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ if env is None else env
    keys = {
        "job": "JOB_NAME",
        "build": "BUILD_NUMBER",
        "branch": "CI_BRANCH",
        "commit": "GIT_COMMIT",
        "failed_stage": "CI_FAILED_STAGE",
    }
    return {k: env[v] for k, v in keys.items() if env.get(v)}


def build_user_prompt(log: str, context: dict[str, str], source: str = "log") -> str:
    header = "\n".join(f"- {k}: {v}" for k, v in context.items()) or "- (문맥 정보 없음)"
    title = (
        "실패한 테스트 (pytest junit XML) + 로그 끝부분"
        if source == "junit"
        else "실패 로그 (마지막 부분)"
    )
    return f"빌드 정보\n{header}\n\n{title}\n<log>\n{log}\n</log>"


def analyze(
    log: str,
    *,
    client: Any,
    model: str = DEFAULT_MODEL,
    context: dict[str, str] | None = None,
    source: str = "log",
    clock: Any = time.monotonic,
) -> AnalysisResult:
    """로그를 분석한다. 어떤 오류가 나도 예외를 밖으로 던지지 않고 ok=False 로 돌려준다."""
    context = context or {}
    result = AnalysisResult(
        ok=False,
        model=model,
        log_lines=log.count("\n") + 1 if log else 0,
        input_source=source,
        context=context,
    )
    if not log.strip():
        result.error = "분석할 로그가 비어 있습니다"
        return result

    started = clock()
    try:
        response = client.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": build_user_prompt(log, context, source)}],
            output_config={"format": {"type": "json_schema", "schema": REPORT_SCHEMA}},
        )
    except Exception as exc:  # 네트워크·인증·요금 한도 등 무엇이든 보고만 하고 넘어간다
        result.error = f"Claude API 호출 실패: {type(exc).__name__}: {exc}"
        result.elapsed_seconds = round(clock() - started, 2)
        return result
    result.elapsed_seconds = round(clock() - started, 2)

    usage = getattr(response, "usage", None)
    if usage is not None:
        result.usage = Usage(
            input_tokens=getattr(usage, "input_tokens", 0) or 0,
            output_tokens=getattr(usage, "output_tokens", 0) or 0,
        )
    result.model = getattr(response, "model", None) or model

    if getattr(response, "stop_reason", None) == "max_tokens":
        result.error = "응답이 max_tokens 에서 잘렸습니다"
        return result
    text = next((b.text for b in response.content if getattr(b, "type", "") == "text"), None)
    if text is None:
        result.error = "Claude 응답에 결과(text)가 없습니다"
        return result
    try:
        report = json.loads(text)
    except json.JSONDecodeError as exc:
        result.error = f"결과 형식이 JSON 이 아닙니다: {exc}"
        return result
    if not isinstance(report, dict):
        result.error = "결과 형식이 올바르지 않습니다"
        return result

    report["evidence"] = [str(e) for e in report.get("evidence", [])][:3]
    if not str(report.get("fix_location", "")).strip():
        report["fix_location"] = guess_location(report)
    report["reproduce"] = clean_reproduce(report.get("reproduce", ""))
    result.report = report
    result.ok = True
    return result


def guess_location(report: dict[str, Any]) -> str:
    """Claude 가 fix_location 을 비워 보냈을 때 원인 · 근거에 나온 첫 파일 경로를 쓴다."""
    texts = [str(report.get("cause", ""))] + [str(e) for e in report.get("evidence", [])]
    for text in texts:
        match = _PATH.search(text)
        if match:
            return f"{match.group(1)} (원인 설명에서 추출)"
    return UNKNOWN_LOCATION


_SHELL_PROMPT = re.compile(r"^(?:\$|>|PS [^>]*>)\s*")
_FENCE_LANGS = {"bash", "sh", "shell", "console", "powershell", "ps1", "cmd", "text"}
_SPLIT_BEFORE_NOTE = " \t(-—–→:;,"


def clean_reproduce(text: Any) -> str:
    """재현 명령을 그대로 복사해 실행할 수 있는 한 줄로 정리한다 (#54).

    - 코드 블록 표시(```), 앞의 $ · > 프롬프트, 감싼 백틱을 뗀다
    - 첫 번째 명령 줄만 남긴다
    - 따옴표 밖의 # 주석과, 따옴표 밖에서 시작하는 한글 설명을 잘라 낸다
      예: "pip install fastapi==0.1210.0 (존재하지 않는 버전)" -> "pip install fastapi==0.1210.0"
    - 옵션의 값(-k 한글이름)이나 경로 안의 한글(tests/한글.py)은 명령의 일부로 둔다
    """
    for raw in str(text or "").replace("```", "\n").splitlines():
        line = raw.strip().strip("`").strip()
        if not line or line.lower() in _FENCE_LANGS or line.startswith("#"):
            continue
        line = _SHELL_PROMPT.sub("", line)
        return _cut_note(line)
    return ""


def _cut_note(line: str) -> str:
    quote = ""
    i = 0
    while i < len(line):
        ch = line[i]
        if quote:
            if ch == quote:
                quote = ""
        elif ch in "'\"":
            quote = ch
        elif ch == "#" and i > 0 and line[i - 1].isspace():
            return line[:i].rstrip()
        elif "\uac00" <= ch <= "\ud7a3":
            if not _is_argument(line, i):
                return line[:i].rstrip(_SPLIT_BEFORE_NOTE + " ")
            # 명령의 인자다. 이 단어 끝까지 건너뛴다.
            while i + 1 < len(line) and not line[i + 1].isspace():
                i += 1
        i += 1
    return line.rstrip()


def _is_argument(line: str, i: int) -> bool:
    """i 위치의 한글이 설명이 아니라 명령의 인자인지 본다.

    - 단어 중간에서 나온 한글: tests/한글.py, --name=값 (단, "(설명" 처럼 괄호 바로 뒤는 설명)
    - 옵션 바로 다음 단어: -k 한글이름
    """
    start = i
    while start > 0 and not line[start - 1].isspace():
        start -= 1
    if start < i:
        return line[i - 1] not in "([{"
    words = line[:start].split()
    if not words:
        return False
    prev = words[-1]
    return prev.startswith("-") and prev.strip("-") != "" and "=" not in prev


def make_client(api_key: str) -> Any:
    import anthropic  # Jenkins 의 분석 컨테이너에서만 설치한다 (앱 이미지에는 없음)

    return anthropic.Anthropic(api_key=api_key, timeout=API_TIMEOUT_SECONDS, max_retries=2)


def to_markdown(result: AnalysisResult) -> str:
    """콘솔 출력용 요약."""
    if not result.ok or not result.report:
        return f"AI 실패 분석을 하지 못했습니다: {result.error}"
    r = result.report
    lines = [
        f"[{r.get('failed_stage', '?')}] {r.get('summary', '')}",
        f"분류: {r.get('category')} / 신뢰도: {r.get('confidence')}",
        f"원인: {r.get('cause', '')}",
        f"수정 위치: {r.get('fix_location', '')}",
        f"재현: {r.get('reproduce', '')}",
    ]
    lines += [f"근거: {e}" for e in r.get("evidence", [])]
    lines.append(
        f"(모델 {result.model}, 입력 {result.usage.input_tokens} / 출력 "
        f"{result.usage.output_tokens} 토큰, {result.elapsed_seconds}초)"
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None, *, client: Any = None) -> int:
    parser = argparse.ArgumentParser(description="CI 실패 로그를 Claude API 로 분석한다")
    parser.add_argument("log_file", help="Build·Test 출력을 모은 로그 파일 (예: ci.log)")
    parser.add_argument("--out", default="analysis.json", help="분석 결과 JSON 경로")
    parser.add_argument("--lines", type=int, default=DEFAULT_TAIL_LINES, help="보낼 마지막 줄 수")
    parser.add_argument(
        "--junit", help="pytest junit XML 경로. 없거나 실패가 없으면 로그 마지막 줄 방식으로 보낸다"
    )
    args = parser.parse_args(argv)

    context = build_context()
    model = os.environ.get("CI_ANALYSIS_MODEL") or DEFAULT_MODEL
    try:
        raw = Path(args.log_file).read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        result = AnalysisResult(ok=False, model=model, context=context)
        result.error = f"로그 파일을 읽지 못했습니다: {exc}"
    else:
        junit_xml = None
        if args.junit:
            try:
                junit_xml = Path(args.junit).read_text(encoding="utf-8", errors="replace")
            except OSError:
                junit_xml = None  # Build 실패·OOM 등으로 파일이 없으면 로그 방식으로 간다
        text, source = build_input(raw, junit_xml, lines=args.lines)
        log = redact(text)
        api_key = os.environ.get("ANTHROPIC_API_KEY", "")
        if client is None and not api_key:
            result = AnalysisResult(ok=False, model=model, context=context)
            result.error = "ANTHROPIC_API_KEY 가 없습니다 (Jenkins Credentials 'anthropic-api-key')"
        else:
            result = analyze(
                log,
                client=client or make_client(api_key),
                model=model,
                context=context,
                source=source,
            )

    Path(args.out).write_text(
        json.dumps(result.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(to_markdown(result))
    # 토큰 사용량은 #38 효과 측정에 쓴다 (Jenkins 콘솔에서 grep)
    print(
        f"analysis usage: ok={result.ok} model={result.model} "
        f"input_tokens={result.usage.input_tokens} output_tokens={result.usage.output_tokens} "
        f"elapsed={result.elapsed_seconds}s source={result.input_source}",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
