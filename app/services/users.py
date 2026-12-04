import secrets

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import User

# 사용자 id 는 순번이 아니라 무작위로 만든다 (#73).
# X-User-Id 는 인증이 아니라서 id 가 순번이면 1, 2, 3 ... 을 차례로 넣어
# 남의 링크를 조회 · 삭제할 수 있었다.
# int4 범위(#56) 안에서, 예전 순번 id(작은 수)와 겹치지 않게 1억 이상에서 고른다.
USER_ID_MIN = 100_000_000
USER_ID_MAX = 2_147_483_647
ID_ATTEMPTS = 5


def find_by_name(db: Session, name: str) -> User | None:
    return db.scalars(select(User).where(User.username == name)).first()


def new_user_id(db: Session) -> int:
    """아직 쓰지 않은 무작위 id. 21억 개 중에서 고르므로 겹치는 일은 거의 없지만 확인한다."""
    for _ in range(ID_ATTEMPTS):
        candidate = USER_ID_MIN + secrets.randbelow(USER_ID_MAX - USER_ID_MIN + 1)
        if db.get(User, candidate) is None:
            return candidate
    raise RuntimeError("사용할 수 있는 사용자 id 를 찾지 못했습니다")


def register_or_enter(db: Session, name: str) -> tuple[User, bool]:
    """닉네임으로 사용자를 찾고, 없으면 만든다. (사용자, 새로 만들었는지) 를 반환한다."""
    user = find_by_name(db, name)
    if user is not None:
        return user, False

    for _ in range(ID_ATTEMPTS):
        user = User(id=new_user_id(db), username=name)
        db.add(user)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            # 같은 닉네임이 동시에 등록된 경우: 먼저 만들어진 사용자로 재진입시킨다.
            existing = find_by_name(db, name)
            if existing is not None:
                return existing, False
            continue  # 같은 id 가 동시에 쓰인 경우: 다른 id 로 다시 시도한다
        db.refresh(user)
        return user, True
    raise RuntimeError("사용자를 만들지 못했습니다")
