"""롤백 출력에서 비밀값을 가린다 (#30).

deployctl.sh 출력(실패 시 앱 로그 30줄 포함)은 에이전트를 거쳐 Discord 스레드에 올라간다.
실행 서버는 배포 폴더의 .env 를 볼 수 있으므로, 출력을 돌려주기 전에
  1) .env 의 비밀 항목(PASSWORD · SECRET · KEY · TOKEN · DATABASE_URL 등) 값을 그대로 찾아 가리고
  2) 흔한 비밀값 형식(URL 의 비밀번호, password=..., Bearer ..., sk-ant-..., Discord 봇 토큰)을 가린다.
비밀값은 이 서버 밖으로 나가지 않는다. 가린 자리는 *** 로 남겨 무엇이 있었는지는 알 수 있게 한다.
"""

import re
from collections.abc import Iterable
from pathlib import Path

MASK = "***"
MIN_SECRET_LENGTH = 6  # 너무 짧은 값(예: "db", "true")은 일반 단어까지 가리게 되므로 값 일치로는 가리지 않는다

_SECRET_KEY = re.compile(r"(PASSWORD|PASSWD|SECRET|TOKEN|API_?KEY|PRIVATE|CREDENTIAL|DATABASE_URL|DSN)", re.I)

_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # scheme://user:비밀번호@host
    (re.compile(r"(\b[a-z][a-z0-9+.-]*://[^:/\s@]+:)[^@\s]+(@)", re.I), rf"\1{MASK}\2"),
    # password=..., POSTGRES_PASSWORD=..., "token": "...", JWT_SECRET_KEY: ...
    # 이름 앞뒤에 다른 글자가 붙어도(_ 포함) 잡는다. 조금 더 가리는 쪽이 새는 것보다 낫다.
    (
        re.compile(
            r"""(\b\w*(?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key)\w*["']?\s*[=:]\s*["']?)[^\s"',;}]+""",
            re.I,
        ),
        rf"\1{MASK}",
    ),
    (re.compile(r"(\bbearer\s+)[A-Za-z0-9._~+/=-]{8,}", re.I), rf"\1{MASK}"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_-]{8,}"), f"sk-ant-{MASK}"),
    # Discord 봇 토큰: base64(봇 ID).타임스탬프.HMAC
    (re.compile(r"\b[MNO][A-Za-z\d_-]{23,27}\.[A-Za-z\d_-]{6}\.[A-Za-z\d_-]{27,}\b"), MASK),
)


def secrets_from_env_file(path: Path) -> list[str]:
    """.env 에서 이름이 비밀값처럼 보이는 항목의 값. 파일이 없거나 못 읽으면 빈 목록."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return []
    values = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.removeprefix("export ").strip()
        value = value.strip().strip("\"'")
        if _SECRET_KEY.search(key) and value:
            values.append(value)
    return values


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    # 긴 값부터 가려야 한 값이 다른 값의 일부일 때도 남김없이 가려진다.
    for value in sorted({s for s in secrets if len(s) >= MIN_SECRET_LENGTH}, key=len, reverse=True):
        text = text.replace(value, MASK)
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return text
