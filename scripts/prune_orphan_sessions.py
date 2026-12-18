"""Delete Redis sessions that no live refresh token belongs to.

Until the refresh fix (refresh keeps the device's session), every token refresh started a new
Redis session and never ended the old one, and sessions have no expiry. Each signed-in phone
left a key behind every 15 minutes of use. This removes those leftovers.

A session is kept when a refresh token that isn't revoked or expired still points at it: the
phone holding that token refreshes into it. Every other session can't be refreshed any more;
the most it still backs is an access token under 15 minutes old, which then signs in again
through its refresh, so nobody is signed out by this.

Dry run by default: it counts and changes nothing. Run with the deployed environment's
variables (DATABASE_URL, REDIS_URL):
    venv/Scripts/python.exe scripts/prune_orphan_sessions.py
    venv/Scripts/python.exe scripts/prune_orphan_sessions.py --apply
"""
import argparse
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from dotenv import load_dotenv

load_dotenv(BASE_DIR / ".env", override=False)
env_name = os.getenv("FLASK_ENV", "development")
env_file = BASE_DIR / f".env.{env_name}"
if env_file.exists():
    load_dotenv(env_file, override=(env_name != "production"))

from sqlalchemy import select

from src.shared.config.database import SessionLocal
from src.shared.config.redis_client import get_redis_client
from src.shared.models.refresh_token import RefreshToken


def live_session_ids(db) -> set[str]:
    now = datetime.now(timezone.utc)
    rows = db.execute(
        select(RefreshToken.session_id).where(
            RefreshToken.is_revoked.is_(False),
            RefreshToken.expires_at > now,
            RefreshToken.session_id.is_not(None),
        ).distinct()
    ).scalars()
    return set(rows)


def orphan_keys(redis, live: set[str]):
    """Session keys whose id isn't in [live]."""
    for key in redis.scan_iter(match="session:*", count=1000):
        name = key.decode() if isinstance(key, bytes) else key
        if name.split(":", 1)[1] not in live:
            yield name


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="delete them (default: only count)")
    args = parser.parse_args(argv)

    db = SessionLocal()
    try:
        live = live_session_ids(db)
    finally:
        db.close()
    redis = get_redis_client()
    total = orphans = 0
    batch: list[str] = []
    for name in orphan_keys(redis, live):
        orphans += 1
        if args.apply:
            batch.append(name)
            if len(batch) >= 500:
                redis.delete(*batch)
                batch.clear()
    if args.apply and batch:
        redis.delete(*batch)
    for _ in redis.scan_iter(match="session:*", count=1000):
        total += 1
    verb = "Deleted" if args.apply else "Would delete"
    print(f"{verb} {orphans} sessions with no live refresh token; {len(live)} sessions are in use.")
    if args.apply:
        print(f"{total} session keys left.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
