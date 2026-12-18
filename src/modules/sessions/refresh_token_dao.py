"""CRUD for refresh_tokens table (SQLAlchemy)."""
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import update
from sqlalchemy.orm import Session

from src.shared.models.refresh_token import RefreshToken


def create(
    db: Session,
    user_id: uuid.UUID,
    hashed_token: str,
    session_id: str,
    expires_at: datetime,
    commit: bool = True,
) -> RefreshToken:
    """With `commit=False` the row is only added: the caller commits it in the same
    transaction as its other changes (a refresh revokes the old token and adds the new one
    together)."""
    row = RefreshToken(
        id=uuid.uuid4(),
        user_id=user_id,
        hashed_token=hashed_token,
        session_id=session_id,
        is_revoked=False,
        expires_at=expires_at,
    )
    db.add(row)
    if commit:
        db.commit()
        db.refresh(row)
    return row


def find_by_id(db: Session, token_id: uuid.UUID) -> Optional[RefreshToken]:
    return db.get(RefreshToken, token_id)


def revoke_by_id(db: Session, token_id: uuid.UUID, commit: bool = True) -> None:
    db.execute(update(RefreshToken).where(RefreshToken.id == token_id).values(is_revoked=True))
    if commit:
        db.commit()


def revoke_all_for_user(
    db: Session, user_id: uuid.UUID, keep_session_id: Optional[str] = None
) -> None:
    """Revoke every refresh token of this user, except the one belonging to `keep_session_id`
    when given (the device that asked to log out everywhere else)."""
    stmt = update(RefreshToken).where(RefreshToken.user_id == user_id)
    if keep_session_id:
        stmt = stmt.where(
            (RefreshToken.session_id.is_(None)) | (RefreshToken.session_id != keep_session_id)
        )
    db.execute(stmt.values(is_revoked=True))
    db.commit()
