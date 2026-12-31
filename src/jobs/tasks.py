"""Scheduled work.

Each task is a thin wrapper: it tags a correlation id, catches and logs, and delegates to a
module that owns the actual logic. Keeping the logic out of here means it stays callable and
testable without a broker.

Every task must be safe to run twice. `acks_late` plus a worker dying mid-job means
redelivery is normal, not exceptional — so each one re-reads and re-validates its target
under a row lock rather than trusting whatever selected it.
"""
import uuid

from src.jobs.celery_app import celery_app
from src.shared.utils.logger import get_logger
from src.shared.utils.request_id import request_id

logger = get_logger(__name__)


def _run(name: str, fn) -> None:
    """Tag, run, and swallow. A scheduled job has no caller to return an error to, so a
    failure is logged and the next tick tries again rather than killing the worker."""
    with request_id(f"{name}:{uuid.uuid4().hex[:8]}"):
        try:
            fn()
        except Exception:
            logger.exception("Scheduled task %s failed", name)


@celery_app.task(name="auctions.close_expired")
def close_expired_auctions() -> None:
    """Close auctions past their end time: capture the winner, release everyone else."""
    from src.modules.bids.auction_closer import close_expired_auctions as run

    _run("auction-close", run)


@celery_app.task(name="auctions.expire_winner_windows")
def expire_winner_windows() -> None:
    """Pass a piece to the next bidder when the winner's window to fix payment has run out."""
    from src.modules.bids.auction_closer import expire_winner_windows as run

    _run("winner-window", run)


@celery_app.task(name="auctions.ending_soon")
def send_ending_soon() -> None:
    """An hour before an auction closes, tell its top bidder once (BACKEND_CHANGES B61)."""
    from src.modules.bids.ending_soon import send_ending_soon as run

    _run("auction-ending-soon", run)


@celery_app.task(name="auctions.refresh_holds")
def refresh_holds() -> None:
    """Re-authorise holds approaching their capture deadline.

    Standalone auctions only — an event auction's window is hours, nowhere near a card
    authorisation's lifetime, so none of its holds are ever selected.
    """
    from src.modules.bids.hold_refresh import refresh_expiring_holds as run

    _run("hold-refresh", run)


@celery_app.task(name="orders.expire_abandoned")
def expire_abandoned_orders() -> None:
    """Put artwork back on sale when a checkout was started and never paid for.

    Nothing else does this: every other release is triggered by a Stripe webhook, and a
    collector who closes the payment sheet produces no webhook at all.
    """
    from src.modules.orders.stale_orders import expire_abandoned_orders as run

    _run("abandoned-orders", run)


@celery_app.task(name="notifications.daily_summary")
def send_daily_summaries() -> None:
    """One push a day with the saves and follows of people on "Daily summary" (the default)."""
    from src.modules.notifications.daily_summary import send_daily_summaries as run

    _run("daily-summary", run)


@celery_app.task(name="events.expire_waitlist_offers")
def expire_waitlist_offers() -> None:
    """Waitlist holds that ran out pass to the next person; waitlists of events that have
    started close (ticketing spec)."""
    from src.modules.events.waitlist_service import expire as run

    _run("waitlist-expiry", run)


@celery_app.task(name="events.send_reminders")
def send_event_reminders() -> None:
    """The day before an event, tell everyone going (BACKEND_CHANGES B14)."""
    from src.modules.events.reminders import send_event_reminders as run

    _run("event-reminders", run)


@celery_app.task(name="events.archive_past")
def archive_past_events() -> None:
    """Archive events whose date has passed and pay hosts their ticket money a day later
    (host_payouts; decision T-1)."""
    from src.modules.events.host_payouts import archive_and_pay as run

    _run("event-archive", run)


@celery_app.task(name="ledger.reconcile")
def reconcile_ledger() -> None:
    """Compare what the books say the platform is holding against what Stripe says.

    Reports; never corrects. An automatic correction would paper over the bug that caused the
    drift and destroy the evidence of it.
    """
    from src.modules.admin.reconciliation import reconcile

    _run("ledger-reconcile", reconcile)


@celery_app.task(name="jobs.run")
def run_job(path: str, *args) -> None:
    """On-demand work queued by src.jobs.dispatch.enqueue (ticket emails and the like)."""
    from src.jobs.dispatch import run_inline

    _run(f"job:{path.rsplit('.', 1)[-1]}", lambda: run_inline(path, *args))


@celery_app.task(name="events.expire_ticket_holds")
def expire_ticket_holds() -> None:
    """Release checkout holds nobody paid for, so the tickets go back on sale."""
    from src.modules.events.ticketing_service import expire_holds as run

    _run("ticket-holds", run)



@celery_app.task(name="orders.auto_complete_delivered")
def auto_complete_delivered() -> None:
    """A delivered order the buyer never confirmed completes after ORDER_AUTO_COMPLETE_DAYS,
    and the artist is paid (Convelio plan D-9)."""
    from src.modules.shipping.shipping_jobs import auto_complete_delivered as run

    _run("auto-complete-delivered", run)


@celery_app.task(name="shipping.flag_stale_shipments")
def flag_stale_shipments() -> None:
    """Convelio shipments gone quiet, and bookings whose outcome is unknown, for ops."""
    from src.modules.shipping.shipping_jobs import flag_stale_shipments as run

    _run("stale-shipments", run)


@celery_app.task(name="accounts.delete_due")
def delete_due_accounts() -> None:
    """Day 30 of "Delete account": the 3-day reminder, the deletion itself, and retrying the
    clean-up (Stripe, media) that could not finish (src/modules/user/account_purge.py)."""
    from src.modules.user.account_purge import run_due as run

    _run("account-deletions", run)
