import secrets
import string

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Url

ALPHABET = string.ascii_letters + string.digits
CODE_LENGTH = 6


def generate_unique_code(db: Session, length: int = CODE_LENGTH, attempts: int = 10) -> str:
    for _ in range(attempts):
        code = "".join(secrets.choice(ALPHABET) for _ in range(length))
        exists = db.scalar(select(Url.id).where(Url.code == code))
        if exists is None:
            return code
    # 충돌이 반복되면 길이를 늘린다
    return generate_unique_code(db, length + 1, attempts)
