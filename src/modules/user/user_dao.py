"""User profile and onboarding DAO."""
import uuid
from typing import Optional

from sqlalchemy.orm import Session

from src.shared.models.user import User


def get_user_by_id(db: Session, user_id: uuid.UUID) -> Optional[User]:
    return db.get(User, user_id)


def update_user_fields(db: Session, user: User, **fields) -> User:
    # A profile photo and cover keep one key per person (s3_paths.build_media_key), so a new
    # one overwrites the old: its small versions are made again (B40).
    from src.shared.storage.image_sizes import forget_url

    for field in ("image", "cover_photo_url"):
        if field in fields:
            for url in {getattr(user, field, None), fields[field]}:
                forget_url(db, url)
    for k, v in fields.items():
        if hasattr(user, k):
            setattr(user, k, v)
    db.commit()
    db.refresh(user)
    return user



