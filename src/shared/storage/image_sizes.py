"""Small versions of every uploaded photo (BACKEND_CHANGES B40).

Photos go from the phone straight to S3 on a presigned PUT, so the API only ever learns an
upload's URL, and kept only the original: a feed tile 180 points wide downloaded the whole
1920 pixel photo. Each photo now also gets a **480** and a **1080** pixel wide JPEG.

* **Made** in the background (`make_sizes`, through `jobs.dispatch`), the first time a response
  carries the photo: the response notes the ones it hasn't seen (one `media_sizes` row each,
  `pending`) and queues them. No write path has to remember to ask, and photos uploaded before
  this shipped are picked up as they're seen (`scripts/backfill_image_sizes.py` does the rest).
* **Returned** as one map next to `data` in every success response (`api_response`):
  `"imageSizes": {"<original url>": {"480": "<url>", "1080": "<url>"}}`, for the photos in
  that response whose small versions are made. A photo still being made, or 480 or narrower,
  isn't in it: the app shows the original, as before.
* **Named** `<original key>@<width>-<8 hex of the original's SHA-1>.jpg`, next to the
  original. A profile photo and cover keep one key per person and are overwritten in place,
  so the hash gives each new photo new names and no cache shows the old one;
  `forget_url` drops the record when the profile changes either.

Never wider than the original, EXIF rotation applied, EXIF (location included) left out, the
colour profile kept, and anything see-through laid on white. Chat photos are left alone:
they're private and shown full size.
"""
from __future__ import annotations

import hashlib
import io
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlalchemy import and_, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import ProgrammingError

from src.shared.models.media_size import (
    SIZE_DONE,
    SIZE_FAILED,
    SIZE_PENDING,
    SIZE_SKIPPED,
    MediaSize,
)
from src.shared.utils.logger import get_logger

logger = get_logger(__name__)

WIDTHS = (480, 1080)
JPEG_QUALITY = 80
MAX_ATTEMPTS = 3
# A failed photo is tried again on a later response, this long after the last try.
RETRY_FAILED_AFTER = timedelta(minutes=10)
# Queued but never made (a worker restarted mid-job): queued again after this long.
REQUEUE_PENDING_AFTER = timedelta(minutes=30)
# A response never queues more than this many new photos (the rest go on the next one).
MAX_KEYS_PER_RESPONSE = 200

JOB = "src.shared.storage.image_sizes.make_sizes"

# Photos on pieces, posts, events, profiles and covers. Not chat, and not the small versions
# themselves (their names carry an "@", which no username or folder does).
_ORIGINAL_KEY = re.compile(r"^[^/@]+/(pieces|posts|events|profile|cover)/[^@]+\.(jpe?g|png|webp)$", re.IGNORECASE)


def _now() -> datetime:
    return datetime.now(timezone.utc)


# Set when the database has no `media_sizes` table yet (migration 062 not run): sizes stay off
# until the process restarts, with one warning instead of an error on every response.
_table_missing = False


def enabled() -> bool:
    """On unless `IMAGE_SIZES=off`; off by default under the test suite, which turns it on
    where it tests it (most tests have no real photos to shrink)."""
    if _table_missing:
        return False
    default = "off" if os.getenv("FLASK_ENV") == "testing" else "on"
    return (os.getenv("IMAGE_SIZES") or default).strip().lower() in ("on", "1", "true", "yes")


def _missing_table(exc: Exception) -> bool:
    """True (and sizes turned off) when `exc` is Postgres saying media_sizes doesn't exist."""
    global _table_missing
    if isinstance(exc, ProgrammingError) and "media_sizes" in str(exc) and "does not exist" in str(exc):
        if not _table_missing:
            logger.warning("No media_sizes table: run `alembic upgrade head` (migration 062). "
                           "imageSizes is off until the server restarts.")
        _table_missing = True
        return True
    return False


def is_original_key(key: str) -> bool:
    return bool(key) and _ORIGINAL_KEY.match(key) is not None


def size_key(key: str, width: int, digest: str) -> str:
    return f"{key}@{width}-{digest[:8]}.jpg"


def _base_url() -> str:
    from src.shared.storage.s3_service import _effective_base_url

    return _effective_base_url().rstrip("/")


def key_for_url(url: Optional[str], base: Optional[str] = None) -> Optional[str]:
    """The storage key of one of our original photos, or None for anything else."""
    if not url or not isinstance(url, str):
        return None
    prefix = (base if base is not None else _base_url()).rstrip("/") + "/"
    if not url.startswith(prefix):
        return None
    key = url[len(prefix):].split("?", 1)[0].split("#", 1)[0]
    return key if is_original_key(key) else None


def collect_keys(data: Any, base: str) -> dict[str, str]:
    """Every original photo URL anywhere in a response, to its key."""
    found: dict[str, str] = {}
    stack = [data]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, (list, tuple)):
            stack.extend(item)
        elif isinstance(item, str) and item not in found:
            key = key_for_url(item, base)
            if key:
                found[item] = key
    return found


def _stale_clause(now: datetime):
    return or_(
        and_(MediaSize.status == SIZE_PENDING, MediaSize.updated_at < now - REQUEUE_PENDING_AFTER),
        and_(
            MediaSize.status == SIZE_FAILED,
            MediaSize.attempts < MAX_ATTEMPTS,
            MediaSize.updated_at < now - RETRY_FAILED_AFTER,
        ),
    )


def _is_stale(row: MediaSize, now: datetime) -> bool:
    if row.status == SIZE_PENDING:
        return row.updated_at < now - REQUEUE_PENDING_AFTER
    if row.status == SIZE_FAILED:
        return row.attempts < MAX_ATTEMPTS and row.updated_at < now - RETRY_FAILED_AFTER
    return False


def sizes_for_response(data: Any) -> dict[str, dict[str, str]]:
    """The `imageSizes` map for one response, queueing the photos not seen yet. Never raises:
    a response is never worse off for this than without it."""
    if data is None or not enabled():
        return {}
    try:
        base = _base_url()
        found = collect_keys(data, base)
        if not found:
            return {}
        return _lookup(found, base)
    except Exception as exc:
        if not _missing_table(exc):
            logger.exception("imageSizes lookup failed; the response goes without it")
        return {}


# Development has no job worker, and the job queue runs work inline there (jobs.dispatch):
# a feed's first load would wait for every photo on it. Locally they're made beside the
# request instead, two at a time.
_local_pool: Optional[ThreadPoolExecutor] = None


def _queue(key: str) -> None:
    global _local_pool
    if os.getenv("FLASK_ENV", "development") == "development":
        if _local_pool is None:
            _local_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="image-sizes")
        _local_pool.submit(_make_quietly, key)
        return
    from src.jobs.dispatch import enqueue

    enqueue(JOB, key)


def _make_quietly(key: str) -> None:
    try:
        make_sizes(key)
    except Exception:
        logger.exception("Couldn't make the small versions of %s", key)


def _lookup(found: dict[str, str], base: str) -> dict[str, dict[str, str]]:
    from src.shared.config.database import SessionLocal

    keys = set(found.values())
    db = SessionLocal()
    try:
        rows = {r.key: r for r in db.execute(select(MediaSize).where(MediaSize.key.in_(keys))).scalars()}
        sizes = {key: dict(row.sizes) for key, row in rows.items() if row.status == SIZE_DONE and row.sizes}
        now = _now()
        missing = sorted(keys - rows.keys())[:MAX_KEYS_PER_RESPONSE]
        stale = [key for key, row in rows.items() if _is_stale(row, now)]
        queue: list[str] = []
        if missing:
            # ON CONFLICT: two responses seeing the same new photo queue it once.
            queue += db.execute(
                insert(MediaSize)
                .values([{"key": k, "status": SIZE_PENDING, "attempts": 0, "created_at": now, "updated_at": now}
                         for k in missing])
                .on_conflict_do_nothing(index_elements=["key"])
                .returning(MediaSize.key)
            ).scalars().all()
        if stale:
            queue += db.execute(
                update(MediaSize)
                .where(MediaSize.key.in_(stale), _stale_clause(now))
                .values(status=SIZE_PENDING, updated_at=now)
                .returning(MediaSize.key)
            ).scalars().all()
        if missing or stale:
            db.commit()
    finally:
        db.close()
    for key in queue:
        _queue(key)
    return {
        url: {width: f"{base}/{small}" for width, small in sizes[key].items()}
        for url, key in found.items()
        if key in sizes
    }


# --- making them --------------------------------------------------------------------------------

def render_sizes(original: bytes) -> tuple[dict[int, bytes], tuple[int, int]]:
    """The JPEGs for each width narrower than the photo, and the photo's size upright."""
    from PIL import Image, ImageOps

    with Image.open(io.BytesIO(original)) as opened:
        icc = opened.info.get("icc_profile")
        image = ImageOps.exif_transpose(opened)
        width, height = image.size
        if image.mode in ("RGBA", "LA", "PA") or (image.mode == "P" and "transparency" in image.info):
            image = image.convert("RGBA")
            flat = Image.new("RGB", image.size, (255, 255, 255))
            flat.paste(image, mask=image.getchannel("A"))
            image = flat
        elif image.mode != "RGB":
            image = image.convert("RGB")
        made: dict[int, bytes] = {}
        for target in WIDTHS:
            if target >= width:
                continue
            small = image.resize((target, max(1, round(height * target / width))), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            # No exif= : the small version carries no EXIF, so no location either.
            options = {"quality": JPEG_QUALITY, "optimize": True, "progressive": True}
            if icc:
                options["icc_profile"] = icc
            small.save(out, "JPEG", **options)
            made[target] = out.getvalue()
    return made, (width, height)


def _read(key: str) -> Optional[bytes]:
    from src.shared.storage.s3_client import get_bucket, get_s3_client, s3_configured

    if s3_configured():
        client = get_s3_client()
        try:
            return client.get_object(Bucket=get_bucket(), Key=key)["Body"].read()
        except client.exceptions.NoSuchKey:
            return None
    from src.shared.storage.local_storage import read_local_file

    return read_local_file(key)


def _write(key: str, data: bytes) -> None:
    from src.shared.storage.s3_client import get_bucket, get_s3_client, s3_configured

    if s3_configured():
        get_s3_client().put_object(
            Bucket=get_bucket(), Key=key, Body=data, ContentType="image/jpeg",
            # The name changes with the photo, so it never needs fetching twice.
            CacheControl="public, max-age=31536000, immutable",
        )
        return
    from src.shared.storage.local_storage import save_local_file

    save_local_file(key, data)


def _delete(keys: list[str]) -> None:
    from src.shared.storage.s3_client import get_bucket, get_s3_client, s3_configured

    if not keys or not s3_configured():
        return
    get_s3_client().delete_objects(
        Bucket=get_bucket(), Delete={"Objects": [{"Key": k} for k in keys], "Quiet": True}
    )


def make_sizes(key: str) -> None:
    """Make one photo's small versions. Safe to run twice (jobs may be delivered again): a
    photo already done or skipped is left alone."""
    from src.shared.config.database import SessionLocal

    if not is_original_key(key):
        return
    db = SessionLocal()
    try:
        row = db.get(MediaSize, key)
        if row is None:
            row = MediaSize(key=key, status=SIZE_PENDING, attempts=0)
            db.add(row)
        elif row.status in (SIZE_DONE, SIZE_SKIPPED):
            return
        row.attempts = (row.attempts or 0) + 1
        try:
            original = _read(key)
            if original is None:
                raise FileNotFoundError(key)
            made, (width, height) = render_sizes(original)
            digest = hashlib.sha1(original).hexdigest()
            sizes = {}
            for target, data in made.items():
                small = size_key(key, target, digest)
                _write(small, data)
                sizes[str(target)] = small
            row.width, row.height = width, height
            row.sizes = sizes or None
            row.status = SIZE_DONE if sizes else SIZE_SKIPPED
            row.error = None
        except Exception as exc:  # unreadable, missing or not an image: tried again later
            row.status = SIZE_FAILED
            row.error = f"{type(exc).__name__}: {exc}"[:500]
            logger.warning("Couldn't make the small versions of %s: %s", key, row.error)
        row.updated_at = _now()
        db.commit()
    finally:
        db.close()


def forget_url(db, url: Optional[str]) -> None:
    """A profile photo or cover changed: its key now holds a new photo, so its small versions
    are made again (on the next response that shows it). Never raises, and never spoils the
    caller's transaction: the profile save goes ahead whatever happens here."""
    if _table_missing:
        return
    try:
        key = key_for_url(url)
        if not key:
            return
        # A savepoint: a failed query here (no table yet) rolls back to it, not the profile save.
        with db.begin_nested():
            row = db.get(MediaSize, key)
            if row is None:
                return
            old = list((row.sizes or {}).values())
            db.delete(row)
        try:
            _delete(old)
        except Exception:
            logger.warning("Couldn't delete the old small versions of %s", key)
    except Exception as exc:
        if not _missing_table(exc):
            logger.exception("Couldn't forget the small versions of %s", url)
