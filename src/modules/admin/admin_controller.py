"""Admin UI controller — renders HTML, not JSON.

Errors are rendered back into the page rather than raised as AppError, since the global
error handler returns JSON and the caller here is a browser.
"""
import uuid

import bcrypt
from flask import g, redirect, render_template, request, url_for
from sqlalchemy import select

from src.shared.config.database import SessionLocal
from src.shared.models import audit
from src.modules.admin import audit_service
from src.shared.models.user import User
from src.shared.models.piece import Piece
from src.shared.models.post import Post
from src.shared.models.social import Comment
from src.shared.models.report import REPORT_RESOLVED, REPORT_DISMISSED
from src.shared.utils.app_error import AppError
from src.shared.utils.logger import get_logger
from src.shared.utils.rate_limit import rate_limit_ip
from src.modules.admin import admin_dao, disputes_service
from src.modules.admin.admin_auth import login_session, logout_session
from src.modules.orders import orders_dao
from src.modules.payments import payouts_service
from src.modules.shipments import shipments_dao
from src.modules.shipping import cancellation, damage_claims
from src.modules.reports import report_dao
from src.modules.reports.report_controller import comment_label

logger = get_logger(__name__)

ORDER_STATUSES = (
    "pending_payment",
    "paid",
    "shipped",
    "awaiting_confirmation",
    "completed",
    "disputed",
    "refunded",
    "cancelled",
    "failed",
)


def login_form():
    return render_template("admin/login.html", error=None)


def login():
    email = (request.form.get("email") or "").strip().lower()
    password = request.form.get("password") or ""

    try:
        # Admin accounts can move money — throttle harder than the consumer login.
        rate_limit_ip("admin_login", limit=5, window_seconds=300)
    except AppError as e:
        return render_template("admin/login.html", error=e.message), 429

    if not email or not password:
        return render_template("admin/login.html", error="Email and password are required."), 400

    db = SessionLocal()
    try:
        user = db.execute(select(User).where(User.email == email)).scalar_one_or_none()
        # One generic message for every failure mode (unknown email, wrong password, not an
        # admin) so this page can't be used to enumerate accounts or discover who is staff.
        invalid = "Invalid credentials."
        if not user or not user.password or not user.is_admin:
            logger.warning("Admin login rejected for %s", email)
            return render_template("admin/login.html", error=invalid), 401
        if not bcrypt.checkpw(password.encode(), user.password.encode()):
            logger.warning("Admin login failed (bad password) for %s", email)
            return render_template("admin/login.html", error=invalid), 401

        login_session(user)
        logger.info("Admin login succeeded for %s", email)
        # The session this creates is what gates refunds and payout releases, so the fact
        # that it was created is itself worth a durable record.
        audit_service.record(
            db, audit.AUDIT_ADMIN_LOGIN, actor=user, subject_type="user", subject_id=user.id
        )
        return redirect(url_for("admin.orders_list"))
    finally:
        db.close()


def logout():
    logout_session()
    return redirect(url_for("admin.login_form"))


def orders_list():
    status = request.args.get("status") or None
    try:
        page = max(int(request.args.get("page", 1)), 1)
    except ValueError:
        page = 1
    per_page = 50

    db = SessionLocal()
    try:
        orders = admin_dao.list_orders(db, status=status, limit=per_page, offset=(page - 1) * per_page)
        total = admin_dao.count_orders(db, status=status)
        return render_template(
            "admin/orders_list.html",
            admin=g.admin,
            orders=orders,
            counts=admin_dao.count_by_status(db),
            statuses=ORDER_STATUSES,
            active_status=status,
            page=page,
            per_page=per_page,
            total=total,
        )
    finally:
        db.close()


def order_detail(order_id: str, error: str = None, notice: str = None):
    db = SessionLocal()
    try:
        oid = _parse_uuid(order_id)
        if not oid:
            return render_template("admin/not_found.html", admin=g.admin), 404
        detail = admin_dao.get_order_full(db, oid)
        if not detail:
            return render_template("admin/not_found.html", admin=g.admin), 404
        return render_template(
            "admin/order_detail.html",
            admin=g.admin,
            error=error,
            notice=notice,
            couriers=shipments_dao.KNOWN_COURIERS,
            shipment_statuses=shipments_dao.VALID_SHIPMENT_STATUSES,
            claim=damage_claims.view(detail.get("dispute"), detail.get("shipment")),
            convelio_cancel=cancellation.view(detail.get("shipment")),
            **detail,
        )
    finally:
        db.close()


def _parse_uuid(raw: str):
    try:
        return uuid.UUID(raw)
    except (ValueError, TypeError, AttributeError):
        return None


def disputes_queue():
    from src.modules.user import account_purge

    db = SessionLocal()
    try:
        status = request.args.get("status", "open") or None
        return render_template(
            "admin/disputes.html",
            admin=g.admin,
            rows=admin_dao.list_disputes(db, status=status),
            failed_payouts=admin_dao.list_failed_payouts(db),
            failed_refunds=admin_dao.list_failed_refunds(db),
            event_payouts=admin_dao.list_event_payouts_needing_attention(db),
            host_debts=admin_dao.list_open_host_debts(db),
            shipments=admin_dao.list_shipments_needing_attention(db),
            accounts=account_purge.held_or_pending(db),
            cancel_view=cancellation.view,
            claim_view=damage_claims.view,
            open_count=admin_dao.count_open_disputes(db),
            failed_count=admin_dao.count_failed_payouts(db),
            active_status=status,
        )
    finally:
        db.close()


def auctions_queue():
    """What is running, and what is stuck.

    Two lists rather than one because they are read for different reasons: the attention list
    is work to do, the live list is a thing to watch during an event.
    """
    db = SessionLocal()
    try:
        return render_template(
            "admin/auctions.html",
            admin=g.admin,
            attention=admin_dao.list_auctions_needing_attention(db),
            live=admin_dao.list_live_auctions(db),
            attention_count=admin_dao.count_auctions_needing_attention(db),
        )
    finally:
        db.close()


def events_queue():
    db = SessionLocal()
    try:
        return render_template(
            "admin/events.html",
            admin=g.admin,
            rows=admin_dao.list_events(db),
        )
    finally:
        db.close()


def feature_event(event_id: str):
    """Feature or unfeature an event: the Events tab's Featured pick is the soonest featured
    event in the viewer's range and place (BACKEND_CHANGES B23)."""
    from datetime import datetime, timezone

    from src.shared.models.event import EVENT_PUBLISHED, Event

    eid = _parse_uuid(event_id)
    if not eid:
        return redirect(url_for("admin.events_queue"))
    featured = request.form.get("featured") == "1"
    db = SessionLocal()
    try:
        event = db.get(Event, eid)
        if event is None:
            return redirect(url_for("admin.events_queue"))
        if featured and event.status != EVENT_PUBLISHED:
            return redirect(url_for("admin.events_queue"))
        event.featured_at = datetime.now(timezone.utc) if featured else None
        db.commit()
        title = event.title
    finally:
        db.close()
    _audit(
        audit.AUDIT_EVENT_FEATURED if featured else audit.AUDIT_EVENT_UNFEATURED,
        subject_id=eid,
        subject_type="event",
        detail={"title": title},
    )
    return redirect(url_for("admin.events_queue"))


def audit_log():
    """Who did what. Read when something has gone wrong and the question is who changed it."""
    db = SessionLocal()
    try:
        action = (request.args.get("action") or "").strip() or None
        try:
            page = max(0, int(request.args.get("page") or 0))
        except ValueError:
            page = 0
        per_page = 100
        return render_template(
            "admin/audit.html",
            admin=g.admin,
            rows=audit_service.recent(
                db, action=action, limit=per_page, offset=page * per_page
            ),
            active_action=action,
            page=page,
            actions=audit.AUDIT_ACTIONS,
        )
    finally:
        db.close()


def reports_queue():
    db = SessionLocal()
    try:
        status = request.args.get("status", "open") or None
        reports = report_dao.list_reports(db, status=status)

        reporter_ids = {r.reporter_id for r in reports}
        reporters = (
            {u.id: u for u in db.execute(select(User).where(User.id.in_(reporter_ids))).scalars()}
            if reporter_ids
            else {}
        )
        piece_ids = {r.target_id for r in reports if r.target_type == "piece"}
        post_ids = {r.target_id for r in reports if r.target_type == "post"}
        user_ids = {r.target_id for r in reports if r.target_type == "user"}
        comment_ids = {r.target_id for r in reports if r.target_type == "comment"}
        comments = (
            {c.id: c for c in db.execute(select(Comment).where(Comment.id.in_(comment_ids))).scalars()}
            if comment_ids
            else {}
        )
        pieces = (
            {p.id: p.title for p in db.execute(select(Piece).where(Piece.id.in_(piece_ids))).scalars()}
            if piece_ids
            else {}
        )
        posts = (
            {
                p.id: (p.caption or "Scene")[:60]
                for p in db.execute(select(Post).where(Post.id.in_(post_ids))).scalars()
            }
            if post_ids
            else {}
        )
        target_users = (
            {u.id: f"@{u.username}" for u in db.execute(select(User).where(User.id.in_(user_ids))).scalars()}
            if user_ids
            else {}
        )

        def target_label(r):
            if r.target_type == "piece":
                return pieces.get(r.target_id, "Deleted piece")
            if r.target_type == "post":
                return posts.get(r.target_id, "Deleted scene")
            if r.target_type == "comment":
                return comment_label(comments.get(r.target_id))
            return target_users.get(r.target_id, "Deleted account")

        rows = [
            {"report": r, "reporter": reporters.get(r.reporter_id), "target_label": target_label(r)}
            for r in reports
        ]
        return render_template(
            "admin/reports.html",
            admin=g.admin,
            rows=rows,
            open_count=report_dao.count_open_reports(db),
            active_status=status,
            error=request.args.get("error"),
            notice=request.args.get("notice"),
        )
    finally:
        db.close()


def resolve_report(report_id: str):
    rid = _parse_uuid(report_id)
    if not rid:
        return redirect(url_for("admin.reports_queue"))
    action = (request.form.get("action") or "").strip()
    note = (request.form.get("note") or "").strip()
    status_map = {"resolve": REPORT_RESOLVED, "remove": REPORT_RESOLVED, "dismiss": REPORT_DISMISSED}
    if action not in status_map:
        return redirect(url_for("admin.reports_queue", error="Choose resolve, remove, or dismiss."))

    db = SessionLocal()
    try:
        report = report_dao.get_report(db, rid)
        if not report:
            return redirect(url_for("admin.reports_queue", error="Report not found."))
        if action == "remove":
            removed = report_dao.remove_reported_target(db, report)
            note = " — ".join(x for x in ("Content removed" if removed else "Already gone", note) if x)
        report_dao.resolve_report(db, report, g.admin.id, status_map[action], note or None)
    finally:
        db.close()
    _audit(
        audit.AUDIT_REPORT_RESOLVED,
        subject_type="report",
        subject_id=rid,
        detail={"outcome": status_map[action]},
        note=note or None,
    )
    return redirect(url_for("admin.reports_queue", notice="Report resolved."))


def create_shipment(order_id: str):
    """Ops recording a booked courier pickup."""
    oid = _parse_uuid(order_id)
    if not oid:
        return redirect(url_for("admin.orders_list"))
    db = SessionLocal()
    try:
        order = orders_dao.get_order_for_update(db, oid)
        if not order:
            return render_template("admin/not_found.html", admin=g.admin), 404
        shipments_dao.create_shipment(
            db,
            order,
            courier=request.form.get("courier"),
            tracking_number=request.form.get("trackingNumber"),
            admin_id=g.admin.id,
            actual_cost_cents=_form_cents(request.form.get("actualShippingCost")),
        )
    except AppError as e:
        return order_detail(order_id, error=e.message)
    finally:
        db.close()
    _audit(
        audit.AUDIT_SHIPMENT_CREATED,
        subject_id=oid,
        detail={"courier": request.form.get("courier")},
    )
    return redirect(url_for("admin.order_detail", order_id=order_id))


def update_shipment(order_id: str):
    oid = _parse_uuid(order_id)
    if not oid:
        return redirect(url_for("admin.orders_list"))
    db = SessionLocal()
    try:
        order = orders_dao.get_order_for_update(db, oid)
        if not order:
            return render_template("admin/not_found.html", admin=g.admin), 404
        shipments_dao.update_shipment(
            db,
            order,
            status=request.form.get("status") or None,
            actual_cost_cents=_form_cents(request.form.get("actualShippingCost")),
        )
    except AppError as e:
        return order_detail(order_id, error=e.message)
    finally:
        db.close()
    _audit(
        audit.AUDIT_SHIPMENT_UPDATED,
        subject_id=oid,
        detail={"status": request.form.get("status")},
    )
    return redirect(url_for("admin.order_detail", order_id=order_id))


def convelio_cancelled(order_id: str):
    """Ops confirms Convelio cancelled a booking whose order was cancelled, and records any
    fee (absorbed by the platform, D2). Safe to press twice."""
    oid = _parse_uuid(order_id)
    if not oid:
        return redirect(url_for("admin.disputes_queue"))
    try:
        result = cancellation.mark_cancelled(oid, g.admin.id, _form_cents(request.form.get("fee")))
    except AppError as e:
        return order_detail(order_id, error=e.message)
    if result["status"] == "done":
        _audit(audit.AUDIT_CONVELIO_CANCELLED, subject_id=oid,
               detail={"feeCents": result["feeCents"]})
    return redirect(url_for("admin.disputes_queue"))


def _form_cents(raw):
    """Ops types dollars; the system stores cents."""
    raw = (raw or "").strip()
    if not raw:
        return None
    try:
        return int(round(float(raw) * 100))
    except ValueError:
        raise AppError("Shipping cost must be a number.", 400)


def resolve_dispute(order_id: str):
    oid = _parse_uuid(order_id)
    if not oid:
        return redirect(url_for("admin.disputes_queue"))
    action = (request.form.get("action") or "").strip()
    reason = (request.form.get("reason") or "").strip()

    if not reason:
        return order_detail(order_id, error="A resolution reason is required — it's the audit record.")
    if action not in ("refund", "release"):
        return order_detail(order_id, error="Choose refund or release.")

    try:
        if action == "refund":
            disputes_service.refund_order(oid, g.admin.id, reason)
            notice = "Collector refunded."
            recorded = audit.AUDIT_REFUND_ISSUED
        else:
            disputes_service.release_order(oid, g.admin.id, reason)
            notice = "Order completed and payout released."
            recorded = audit.AUDIT_PAYOUT_RELEASED
    except AppError as e:
        return order_detail(order_id, error=e.message)

    # After the action has committed. Recording an intention that then failed would produce
    # a log of things that did not happen.
    _audit(recorded, subject_id=oid, note=reason)
    return order_detail(order_id, notice=notice)


def retry_payout(order_id: str):
    oid = _parse_uuid(order_id)
    if not oid:
        return redirect(url_for("admin.orders_list"))
    try:
        result = payouts_service.retry_payout(oid)
    except AppError as e:
        return order_detail(order_id, error=e.message)
    if result.get("status") == "released":
        _audit(
            audit.AUDIT_PAYOUT_RETRIED,
            subject_id=oid,
            detail={"amountCents": result.get("amountCents")},
        )
        return order_detail(order_id, notice="Payout released.")
    return order_detail(order_id, error=result.get("reason") or "Payout could not be released.")


def retry_refund(order_id: str):
    """Run a refund that failed at Stripe again, through the same path as any admin refund.

    Safe to press more than once: each payment can only be refunded once, and a payment
    Stripe already refunded counts as done (refunds_service). The payout stays blocked until
    the refund goes through."""
    from sqlalchemy import select

    from src.shared.models.refund import LEG_LATE, REFUND_SUCCEEDED, Refund

    oid = _parse_uuid(order_id)
    if not oid:
        return redirect(url_for("admin.disputes_queue"))
    db = SessionLocal()
    try:
        pending = db.execute(
            select(Refund).where(
                Refund.order_id == oid, Refund.leg != LEG_LATE, Refund.status != REFUND_SUCCEEDED
            )
        ).scalars().first()
        reason = (pending.reason if pending else None) or "Retried after a failed refund."
    finally:
        db.close()
    try:
        result = disputes_service.refund_order(oid, g.admin.id, reason)
    except AppError as e:
        return order_detail(order_id, error=e.message)
    _audit(
        audit.AUDIT_REFUND_ISSUED,
        subject_id=oid,
        detail={"amountCents": result.get("amountCents"), "retried": True},
    )
    return order_detail(order_id, notice="Refund went through. The payout stays cancelled.")


def _audit(action: str, *, subject_id, subject_type: str = "order",
           detail: dict | None = None, note: str | None = None) -> None:
    """Record an ops action against the logged-in admin.

    Opens its own session: the services above manage their own transactions and have already
    committed by the time this runs, so borrowing one of theirs would mean either reopening a
    closed session or holding one open across a Stripe call.
    """
    db = SessionLocal()
    try:
        audit_service.record(
            db, action,
            actor=db.get(User, g.admin.id) if getattr(g, "admin", None) else None,
            subject_type=subject_type,
            subject_id=subject_id,
            detail=detail,
            note=note,
        )
    finally:
        db.close()


def retry_ticket_refund(refund_id: str):
    """Retry a ticket refund that failed at Stripe (Phase 4). Safe to press twice."""
    from src.modules.events import ticket_refunds

    rid = _parse_uuid(refund_id)
    if not rid:
        return redirect(url_for("admin.disputes_queue"))
    try:
        result = ticket_refunds.retry(rid, g.admin.id)
        _audit(audit.AUDIT_REFUND_ISSUED, subject_id=rid, subject_type="refund",
               detail={"amountCents": result.get("amountCents"), "retried": True, "tickets": True})
    except AppError as e:
        logger.warning("Ticket refund retry %s: %s", refund_id, e.message)
    return redirect(url_for("admin.disputes_queue"))


def retry_event_payout(event_id: str):
    """Retry a host's ticket payout (Phase 4)."""
    from src.modules.events import host_payouts

    eid = _parse_uuid(event_id)
    if not eid:
        return redirect(url_for("admin.disputes_queue"))
    try:
        result = host_payouts.retry(eid)
        _audit(audit.AUDIT_PAYOUT_RELEASED, subject_id=eid, subject_type="event",
               detail={"amountCents": result.get("amountCents"), "event": True,
                       "status": result.get("status")})
    except AppError as e:
        logger.warning("Event payout retry %s: %s", event_id, e.message)
    return redirect(url_for("admin.disputes_queue"))



def retry_booking(order_id: str):
    """Book a Convelio shipment again after Convelio refused it (Phase 8). Not offered for an
    unknown outcome: that one may already exist (D-6)."""
    from src.modules.shipping import booking_service

    oid = _parse_uuid(order_id)
    if not oid:
        return redirect(url_for("admin.disputes_queue"))
    result = booking_service.book_order(str(oid), retry=True)
    _audit(audit.AUDIT_SHIPMENT_UPDATED, subject_id=oid,
           detail={"rebooked": True, "bookingState": result.get("state"), "reason": result.get("reason")})
    return redirect(url_for("admin.disputes_queue"))
