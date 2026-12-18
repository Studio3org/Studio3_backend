"""Finish the accounts deleted before the 30-day flow shipped (Dec 2026).

The old immediate delete left five things behind: the Stripe payout account, the Stripe
customer, saved addresses, pieces and Scenes only marked deleted, and the media files. On
production that is 4 accounts, @abott's among them. This runs the day-30 clean-up on every
account deleted the old way (deleted, and never finished): addresses and content now, then
Stripe and media through the same code the daily job uses. What still can't be done (money
left in a Stripe balance, say) is kept and retried by the daily job, and listed in admin.

The media folder was named after the username, which the old delete overwrote, so the
original handle is read back from the "account deleted" audit entry.

Usage (from a shell with the deployed environment's variables):
    .venv/bin/python scripts/finish_old_deletions.py            # dry run: lists what it would do
    .venv/bin/python scripts/finish_old_deletions.py --apply
"""
import argparse
import os
import re
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(BASE_DIR / ".env", override=False)
env_name = os.getenv("FLASK_ENV", "development")
env_file = BASE_DIR / f".env.{env_name}"
if env_file.exists():
    load_dotenv(env_file, override=(env_name != "production"))


def old_handle(db, user) -> str | None:
    from sqlalchemy import select

    from src.shared.models.audit import AUDIT_ACCOUNT_DELETED, AuditEvent

    label = db.execute(
        select(AuditEvent.actor_label).where(
            AuditEvent.subject_id == user.id, AuditEvent.action == AUDIT_ACCOUNT_DELETED
        ).limit(1)
    ).scalar_one_or_none()
    match = re.search(r"@([A-Za-z0-9._]+)\)?$", label or "")
    return match.group(1).lower() if match else None


def main(apply: bool) -> int:
    from sqlalchemy import delete, select

    from src.modules.user import account_purge
    from src.shared.config.database import SessionLocal
    from src.shared.models.address import Address
    from src.shared.models.user import User

    db = SessionLocal()
    try:
        users = list(db.execute(
            select(User).where(
                User.deleted_at.is_not(None), User.purge_finished_at.is_(None),
                User.purge_pending.is_(None),
            )
        ).scalars())
        print(f"{len(users)} account(s) deleted the old way and never finished.")
        for user in users:
            handle = old_handle(db, user)
            pending = {}
            if user.stripe_account_id:
                pending["stripeAccount"] = user.stripe_account_id
            if user.stripe_customer_id:
                pending["stripeCustomer"] = user.stripe_customer_id
            if handle:
                pending["mediaPrefix"] = f"{handle}/"
            addresses = db.query(Address).filter_by(user_id=user.id).count()
            print(f"- {user.id} (was @{handle or '?'}): {addresses} address(es), "
                  f"to clean up: {', '.join(pending) or 'nothing outside the database'}")
            if not apply:
                continue
            user.pickup_address_id = None
            db.flush()
            db.execute(delete(Address).where(Address.user_id == user.id))
            user.name = account_purge.DELETED_NAME
            user.account_state = "deleted"
            db.commit()
            account_purge._hard_delete_content(db, user.id)
            user.purge_pending = pending or None
            db.commit()
            left = account_purge.finish(db, user) if pending else {}
            if not pending:
                user.purge_finished_at = user.deleted_at
                db.commit()
            print(f"  done; left for the daily job: {left or 'nothing'}")
        if not apply:
            print("Dry run. Run again with --apply to do it.")
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true", help="Do it (default: only list).")
    sys.exit(main(parser.parse_args().apply))
