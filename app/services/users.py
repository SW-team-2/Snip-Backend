from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models import User


def find_by_name(db: Session, name: str) -> User | None:
    return db.scalars(select(User).where(User.username == name)).first()


def register_or_enter(db: Session, name: str) -> tuple[User, bool]:
    """닉네임으로 사용자를 찾고, 없으면 만든다. (사용자, 새로 만들었는지) 를 반환한다."""
    user = find_by_name(db, name)
    if user is not None:
        return user, False

    user = User(username=name)
    db.add(user)
    try:
        db.commit()
    except IntegrityError:
        # 같은 닉네임이 동시에 등록된 경우: 먼저 만들어진 사용자로 재진입시킨다.
        db.rollback()
        existing = find_by_name(db, name)
        if existing is None:
            raise
        return existing, False

    db.refresh(user)
    return user, True
