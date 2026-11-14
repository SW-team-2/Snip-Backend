"""롤백 승인 토큰 검증 (#30).

에이전트(snip-ops-agent)가 Discord 에서 [롤백 승인] 을 받으면 토큰을 만들고, 실행 서버가 여기서 검사한다.
토큰은 Claude 에게 전달되지 않는다. Claude 는 실행 서버에 접근할 수도 없다.

형식: v1.<payload>.<서명>   (payload · 서명은 base64url, 패딩 없음)
  payload = {"tag": 이미지 태그, "by": 승인자, "exp": 만료(unix 초), "nonce": 임의 문자열, "msg": 보고 메시지 ID}
  서명    = HMAC-SHA256(secrets/ops_rollback_secret, "v1.<payload>")

검사: 서명 → 만료(최대 10분) → 대상 태그 일치 → 한 번만 사용(nonce 를 파일에 기록, 재시작해도 유지).
"""

import base64
import binascii
import hashlib
import hmac
import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VERSION = "v1"
MAX_TTL_SECONDS = 600
CLOCK_SKEW_SECONDS = 30  # 에이전트와 실행 서버는 같은 호스트지만 여유를 둔다
MAX_APPROVER_LENGTH = 100


class ApprovalError(Exception):
    """승인 토큰이 없거나 유효하지 않음. 메시지는 그대로 에이전트에 전달된다."""


@dataclass(frozen=True)
class Approval:
    image_tag: str
    approved_by: str
    expires_at: int
    nonce: str
    message_id: str


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def verify_token(token: str, secret: bytes, image_tag: str, now: float | None = None) -> Approval:
    now = time.time() if now is None else now
    parts = token.split(".")
    if len(parts) != 3 or parts[0] != VERSION:
        raise ApprovalError("승인 토큰 형식이 올바르지 않습니다")

    # 서명을 먼저 확인한다. 서명이 맞지 않으면 payload 를 해석하지 않는다.
    expected = hmac.new(secret, f"{parts[0]}.{parts[1]}".encode(), hashlib.sha256).digest()
    try:
        signature = _b64decode(parts[2])
    except (binascii.Error, ValueError) as exc:
        raise ApprovalError("승인 토큰 형식이 올바르지 않습니다") from exc
    if not hmac.compare_digest(signature, expected):
        raise ApprovalError("승인 토큰 서명이 올바르지 않습니다")

    try:
        payload: Any = json.loads(_b64decode(parts[1]))
    except (binascii.Error, ValueError) as exc:
        raise ApprovalError("승인 토큰 내용을 읽지 못했습니다") from exc
    if not isinstance(payload, dict):
        raise ApprovalError("승인 토큰 내용을 읽지 못했습니다")

    tag, by, exp = payload.get("tag"), payload.get("by"), payload.get("exp")
    nonce, msg = payload.get("nonce"), payload.get("msg", "")
    if not (
        isinstance(tag, str)
        and isinstance(by, str)
        and 0 < len(by) <= MAX_APPROVER_LENGTH
        and isinstance(exp, int)
        and isinstance(nonce, str)
        and 16 <= len(nonce) <= 128
        and isinstance(msg, str)
    ):
        raise ApprovalError("승인 토큰에 필요한 값이 없습니다")
    if exp <= now:
        raise ApprovalError("승인 토큰이 만료되었습니다 (승인 후 10분)")
    if exp - now > MAX_TTL_SECONDS + CLOCK_SKEW_SECONDS:
        raise ApprovalError("승인 토큰의 유효 기간이 10분을 넘습니다")
    if tag != image_tag:
        raise ApprovalError(f"승인된 태그({tag})와 요청한 태그({image_tag})가 다릅니다")
    return Approval(image_tag=tag, approved_by=by, expires_at=exp, nonce=nonce, message_id=msg)


class NonceStore:
    """사용한 승인 토큰(nonce)을 파일에 남긴다. 실행 서버가 재시작해도 같은 토큰을 다시 쓰지 못한다.

    만료된 항목은 쓸 때마다 지운다(토큰 자체가 만료되면 어차피 거부되므로).
    파일을 쓰지 못하면 OSError 를 그대로 올린다. 호출하는 쪽은 실행을 거부해야 한다(fail closed).
    """

    def __init__(self, path: Path):
        self.path = path
        self._lock = threading.Lock()

    def consume(self, nonce: str, expires_at: int, now: float | None = None) -> bool:
        """처음 쓰는 nonce 면 기록하고 True, 이미 쓴 것이면 False."""
        now = time.time() if now is None else now
        with self._lock:
            live = {n: exp for n, exp in self._load().items() if exp > now}
            if nonce in live:
                return False
            live[nonce] = expires_at
            self._write(live)
            return True

    def _load(self) -> dict[str, int]:
        if not self.path.is_file():
            return {}
        entries: dict[str, int] = {}
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                item = json.loads(line)
                entries[str(item["nonce"])] = int(item["exp"])
            except (ValueError, KeyError, TypeError):
                continue  # 손상된 줄은 건너뛴다
        return entries

    def _write(self, entries: dict[str, int]) -> None:
        tmp = self.path.with_name(self.path.name + ".tmp")
        body = "".join(json.dumps({"nonce": n, "exp": e}) + "\n" for n, e in entries.items())
        tmp.write_text(body, encoding="utf-8")
        os.replace(tmp, self.path)
