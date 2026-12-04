"""MediaSize: the small versions of one uploaded photo (BACKEND_CHANGES B40).

Photos go from the phone straight to S3, so the API never holds the bytes and keeps only the
original. Feeds and grids show them 180 points wide, so each photo also gets a 480 and a
1080 pixel wide JPEG, made in the background (src/shared/storage/image_sizes.py). One row
per original, keyed by its storage key, so the record survives a change of public base URL.

* status: `pending` (queued), `done` (sizes made), `skipped` (480 or narrower: the original
  is small already), `failed` (couldn't read or decode it; tried again a few times).
* sizes: width -> the small version's key, e.g. {"480": "...@480-1a2b3c4d.jpg"}. Only the
  widths narrower than the original.
"""
from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, Column, DateTime, Integer, String, Text
from sqlalchemy.dialects.postgresql import JSONB

from src.shared.config.database import Base

SIZE_PENDING = "pending"
SIZE_DONE = "done"
SIZE_SKIPPED = "skipped"
SIZE_FAILED = "failed"
SIZE_STATUSES = (SIZE_PENDING, SIZE_DONE, SIZE_SKIPPED, SIZE_FAILED)


def utc_now():
    return datetime.now(timezone.utc)


class MediaSize(Base):
    __tablename__ = "media_sizes"
    __table_args__ = (
        CheckConstraint("status IN ('pending','done','skipped','failed')", name="ck_media_sizes_status"),
    )

    key = Column(Text, primary_key=True)
    status = Column(String(10), nullable=False, default=SIZE_PENDING, server_default=SIZE_PENDING)
    sizes = Column(JSONB, nullable=True)
    width = Column(Integer, nullable=True)
    height = Column(Integer, nullable=True)
    attempts = Column(Integer, nullable=False, default=0, server_default="0")
    error = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), nullable=False, default=utc_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=utc_now, onupdate=utc_now)
