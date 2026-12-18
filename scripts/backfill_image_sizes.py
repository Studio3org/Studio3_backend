"""Make the 480 and 1080 wide versions of photos uploaded before B40 shipped (and the 160 of
profile photos made before B54).

New photos don't need this: the first response that carries one queues it
(src/shared/storage/image_sizes.py). This goes over the whole bucket (or the local media
folder in development) for the rest, so a photo nobody has opened since is ready too.

Run it once after deploying B40, from a shell with the deployed environment's variables
(DATABASE_URL, S3_BUCKET and the AWS keys). It makes each photo here, one at a time, so it
doesn't flood the job queue; run it again any time, it skips what's done.

Usage:
    venv/Scripts/python.exe scripts/backfill_image_sizes.py --dry-run
    venv/Scripts/python.exe scripts/backfill_image_sizes.py
    venv/Scripts/python.exe scripts/backfill_image_sizes.py --retry-failed --limit 500
"""
import argparse
import os
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from dotenv import load_dotenv

load_dotenv(BASE_DIR / ".env", override=False)
env_name = os.getenv("FLASK_ENV", "development")
env_file = BASE_DIR / f".env.{env_name}"
if env_file.exists():
    load_dotenv(env_file, override=(env_name != "production"))

from src.shared.config.database import SessionLocal
from src.shared.models.media_size import SIZE_DONE, SIZE_FAILED, SIZE_SKIPPED, MediaSize
from src.shared.storage import image_sizes
from src.shared.storage.local_storage import UPLOAD_DIR
from src.shared.storage.s3_client import get_bucket, get_s3_client, s3_configured


def original_keys():
    """Every original photo key in storage, in no particular order."""
    if s3_configured():
        paginator = get_s3_client().get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=get_bucket()):
            for obj in page.get("Contents", []):
                if image_sizes.is_original_key(obj["Key"]):
                    yield obj["Key"]
        return
    if UPLOAD_DIR.is_dir():
        for path in UPLOAD_DIR.rglob("*"):
            key = path.relative_to(UPLOAD_DIR).as_posix()
            if path.is_file() and image_sizes.is_original_key(key):
                yield key


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--dry-run", action="store_true", help="count what would be made, make nothing")
    parser.add_argument("--retry-failed", action="store_true", help="try the ones that failed before again")
    parser.add_argument("--limit", type=int, default=0, help="stop after making this many (0 = all)")
    args = parser.parse_args()

    where = f"s3://{get_bucket()}" if s3_configured() else str(UPLOAD_DIR)
    print(f"Photos in {where}")
    counts = {"seen": 0, "already": 0, "made": 0, "skipped": 0, "failed": 0}
    db = SessionLocal()
    try:
        for key in original_keys():
            counts["seen"] += 1
            row = db.get(MediaSize, key)
            # Done, unless a width was added since (a profile photo's 160, B54).
            if row is not None and (
                (row.status in (SIZE_DONE, SIZE_SKIPPED) and not image_sizes.missing_widths(row))
                or (row.status == SIZE_FAILED and not args.retry_failed)
            ):
                counts["already"] += 1
                continue
            if args.dry_run:
                counts["made"] += 1
                continue
            if row is not None and row.status == SIZE_FAILED:
                row.status = "pending"
                db.commit()
            image_sizes.make_sizes(key)
            db.expire_all()
            status = db.get(MediaSize, key).status
            counts["made" if status == SIZE_DONE else "skipped" if status == SIZE_SKIPPED else "failed"] += 1
            if args.limit and counts["made"] >= args.limit:
                break
    finally:
        db.close()
    label = "would make" if args.dry_run else "made"
    print(f"{counts['seen']} photos: {counts['made']} {label}, {counts['already']} already done or failed before, "
          f"{counts['skipped']} small already, {counts['failed']} failed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
