"""Order money math and the ledger postings for each money event.

Every commission/fee calculation lives here so the split is defined exactly once. The
ledger postings live here too, next to the math they encode, so a change to the fee model
is a single-file change.
"""

from sqlalchemy.orm import Session

from src.shared.config import commission as commission_policy
from src.shared.config.stripe_client import platform_currency
from src.shared.ledger import ledger_service
from src.shared.ledger.ledger_service import get_platform_account, get_seller_account
from src.shared.models.ledger import (
    ACCOUNT_AUCTION_ESCROW,
    ACCOUNT_HOST_RECEIVABLE,
    ACCOUNT_PLATFORM_BANK,
    ACCOUNT_PLATFORM_CLEARING,
    ACCOUNT_PLATFORM_REVENUE,
    ACCOUNT_SHIPPING_COSTS,
    ACCOUNT_STRIPE_FEES,
    ACCOUNT_TAX_PAYABLE,
    CREDIT,
    DEBIT,
    TXN_AUCTION_CAPTURED,
    TXN_AUCTION_REFUNDED,
    TXN_EVENT_PAYOUT,
    TXN_HOST_FEE_DEBT,
    TXN_LATE_PAYMENT_REFUNDED,
    TXN_ORDER_PAID,
    TXN_PAYOUT_RELEASED,
    TXN_REFUND_FEE_CORRECTION,
    TXN_REFUND_ISSUED,
    TXN_SHIPPING_COST_RECORDED,
    TXN_TICKET_ORDER_PAID,
    TXN_TICKET_REFUNDED,
    TXN_TRANSFER_REVERSED,
)
from src.shared.models.order import Order


def order_commission_bps(order: Order) -> int:
    """The rate this order was sold at.

    Always the snapshot stored on the row, never today's configured rate: a refund or payout
    recomputed from config would restate an order sold under a different tier.
    """
    return order.commission_bps


def commission_cents(artwork_cents: int, bps: int) -> int:
    """Platform commission, taken on the artwork price only — never on shipping or tax,
    which aren't the platform's to take a cut of.

    `bps` is required rather than looked up. Every caller either has an order, and therefore
    a snapshotted rate, or is quoting a hypothetical — and the two must not be confused.
    """
    return commission_policy.commission_cents(artwork_cents, bps)


def artist_share_cents(artwork_cents: int, bps: int) -> int:
    """What the artist receives. Commission comes out of the price, never on top of it."""
    return commission_policy.net_cents(artwork_cents, bps)


def book_order_paid(
    db: Session,
    order: Order,
    stripe_fee_cents: int,
    commit: bool = True,
):
    """Book the money that arrived when a collector's payment succeeded.

        debit  platform_clearing   balance - stripe_fee (what actually landed in Stripe now)
        debit  stripe_fees         stripe_fee           (the processing fee, absorbed)
        debit  auction_escrow      prepaid              (money already collected, cleared)
        credit seller_payable      artwork - commission (owed to the artist, held)
        credit platform_revenue    commission + shipping
        credit tax_payable         tax                  (owed onward, not income)

    Debiting the full total would leave platform_clearing permanently out of step with the
    real Stripe balance, so the exact fee from the charge's balance_transaction is required
    here rather than an estimate.

    `prepaid_cents` is what an auction win already collected when the close captured the
    winner's hold. That money reached the Stripe balance then, not now, and was booked into
    auction_escrow at the time — so here it is *cleared out of escrow* rather than debited to
    clearing a second time. Treating it as newly arrived would double-count the whole hammer
    price in the platform's asset accounts. `stripe_fee_cents` covers only this charge; the
    fee on the earlier capture was booked with it.
    """
    bps = order_commission_bps(order)
    artist = artist_share_cents(order.artwork_cents, bps)
    commission = commission_cents(order.artwork_cents, bps)
    currency = platform_currency().upper()
    prepaid = order.prepaid_cents or 0
    balance_cents = order.total_cents - prepaid

    entries = [
        (get_platform_account(db, ACCOUNT_PLATFORM_CLEARING, currency), DEBIT,
         balance_cents - stripe_fee_cents),
        (get_platform_account(db, ACCOUNT_STRIPE_FEES, currency), DEBIT, stripe_fee_cents),
        (get_platform_account(db, ACCOUNT_AUCTION_ESCROW, currency), DEBIT, prepaid),
        (get_seller_account(db, order.seller_id, currency), CREDIT, artist),
        (get_platform_account(db, ACCOUNT_PLATFORM_REVENUE, currency), CREDIT,
         commission + order.shipping_cents),
        (get_platform_account(db, ACCOUNT_TAX_PAYABLE, currency), CREDIT, order.tax_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_ORDER_PAID,
        entries=entries,
        idempotency_key=f"order_paid:{order.id}",
        order_id=order.id,
        description=f"Payment captured for order {order.id}",
        commit=commit,
    )


def book_payout_released(db: Session, order: Order, amount_cents: int, commit: bool = True):
    """Money leaving the platform balance to the artist's Connect account. Clears what the
    seller_payable account said we owed."""
    entries = [
        (get_seller_account(db, order.seller_id), DEBIT, amount_cents),
        (get_platform_account(db, ACCOUNT_PLATFORM_CLEARING), CREDIT, amount_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_PAYOUT_RELEASED,
        entries=entries,
        idempotency_key=f"payout_released:{order.id}",
        order_id=order.id,
        description=f"Payout released to artist for order {order.id}",
        commit=commit,
    )


def book_refund_issued(db: Session, order: Order, commit: bool = True):
    """Reverse of book_order_paid, with one deliberate asymmetry: **Stripe does not return
    its processing fee on a refund**.

        debit  seller_payable      artwork - commission
        debit  platform_revenue    commission + shipping
        debit  tax_payable         tax
        credit platform_clearing   total                 (every cent leaves the Stripe balance)

    The stripe_fees debit booked when the payment arrived simply stands: that is the platform
    being down by the fee, which is the truth. This used to credit stripe_fees with the fee and
    clearing with total minus fee — as if Stripe had handed the fee back — leaving clearing a
    fee higher than the real Stripe balance after every refund (BE-1).

    An auction order's total includes the hammer price, which was refunded as its own leg;
    it leaves the balance too, so clearing takes the full total either way.
    """
    bps = order_commission_bps(order)
    artist = artist_share_cents(order.artwork_cents, bps)
    commission = commission_cents(order.artwork_cents, bps)

    entries = [
        (get_seller_account(db, order.seller_id), DEBIT, artist),
        (get_platform_account(db, ACCOUNT_PLATFORM_REVENUE), DEBIT,
         commission + order.shipping_cents),
        (get_platform_account(db, ACCOUNT_TAX_PAYABLE), DEBIT, order.tax_cents),
        (get_platform_account(db, ACCOUNT_PLATFORM_CLEARING), CREDIT, order.total_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_REFUND_ISSUED,
        entries=entries,
        idempotency_key=f"refund_issued:{order.id}",
        order_id=order.id,
        description=f"Refund issued to collector for order {order.id}",
        commit=commit,
    )


def book_shipping_cost(
    db: Session, order: Order, actual_cost_cents: int, commit: bool = True,
    *, charge: str | None = None,
):
    """What the courier actually charged, paid from the platform's own funds outside
    Stripe — hence platform_bank, not platform_clearing. Without this the books only ever
    show the flat rate collected from the buyer and overstate platform revenue.

    `charge` names a further charge on the same order beyond the shipping itself (e.g.
    `convelio_cancel_fee`): same accounts, its own idempotency key, so it is booked once and
    is not swallowed by the order's shipping-cost posting."""
    entries = [
        (get_platform_account(db, ACCOUNT_SHIPPING_COSTS), DEBIT, actual_cost_cents),
        (get_platform_account(db, ACCOUNT_PLATFORM_BANK), CREDIT, actual_cost_cents),
    ]
    key = f"shipping_cost:{order.id}" + (f":{charge}" if charge else "")
    what = f"Courier cost ({charge.replace('_', ' ')})" if charge else "Courier cost"
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_SHIPPING_COST_RECORDED,
        entries=entries,
        idempotency_key=key,
        order_id=order.id,
        description=f"{what} for order {order.id}",
        commit=commit,
    )


def book_transfer_reversed(
    db: Session, order: Order, amount_cents: int, reversal_id: str, commit: bool = True
):
    """A transfer that was clawed back after the fact — money returns to the platform
    balance and is owed to the artist again."""
    entries = [
        (get_platform_account(db, ACCOUNT_PLATFORM_CLEARING), DEBIT, amount_cents),
        (get_seller_account(db, order.seller_id), CREDIT, amount_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_TRANSFER_REVERSED,
        entries=entries,
        idempotency_key=f"transfer_reversed:{reversal_id}",
        order_id=order.id,
        description=f"Transfer reversed for order {order.id}",
        commit=commit,
    )


def book_auction_captured(
    db: Session,
    auction,
    hold,
    stripe_fee_cents: int,
    commit: bool = True,
):
    """Book the hammer price taken when an auction closed on a winner.

        debit  platform_clearing   amount - stripe_fee
        debit  stripe_fees         stripe_fee
        credit auction_escrow      amount

    This happens before any order exists, which is exactly why it needs its own posting. The
    alternative — waiting for checkout — meant a winner who never completed left real money
    in the Stripe balance with no ledger record of it at all.

    Escrow is a liability, not income: the platform is holding the money for a sale that has
    not completed yet. It is cleared by book_order_paid, or given back by
    book_auction_refunded.
    """
    currency = platform_currency().upper()
    entries = [
        (get_platform_account(db, ACCOUNT_PLATFORM_CLEARING, currency), DEBIT,
         hold.amount_cents - stripe_fee_cents),
        (get_platform_account(db, ACCOUNT_STRIPE_FEES, currency), DEBIT, stripe_fee_cents),
        (get_platform_account(db, ACCOUNT_AUCTION_ESCROW, currency), CREDIT, hold.amount_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_AUCTION_CAPTURED,
        entries=entries,
        # Keyed on the hold, not the auction: a cascade captures more than one hold against
        # the same auction, and they are separate movements of real money.
        idempotency_key=f"auction_captured:{hold.id}",
        description=f"Hammer price captured for auction {auction.id}",
        commit=commit,
    )


def book_auction_refunded(db: Session, auction, hold, commit: bool = True):
    """Give a captured hammer price back — a forfeited winner, or a sale that cannot complete.

        debit  auction_escrow      amount
        credit platform_clearing   amount

    The same asymmetry as book_refund_issued applies: Stripe does not return its processing
    fee on a refund, so the stripe_fees debit booked at capture stands and the platform is
    down by that fee. Crediting it back would show money the platform does not have.
    """
    currency = platform_currency().upper()
    entries = [
        (get_platform_account(db, ACCOUNT_AUCTION_ESCROW, currency), DEBIT, hold.amount_cents),
        (get_platform_account(db, ACCOUNT_PLATFORM_CLEARING, currency), CREDIT, hold.amount_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_AUCTION_REFUNDED,
        entries=entries,
        idempotency_key=f"auction_refunded:{hold.id}",
        description=f"Hammer price refunded for auction {auction.id}",
        commit=commit,
    )


def book_late_payment_refunded(
    db: Session, order, intent_id: str, stripe_fee_cents: int, commit: bool = True,
    *, ledger_order_id=...,
):
    """A payment that succeeded after its order was cancelled, refunded straight back.

        debit  stripe_fees         fee
        credit platform_clearing   fee

    Nothing was booked when the money arrived — the order was already cancelled, so there was
    no sale to book — and the refund sent every cent of it back. What is left is the fee
    Stripe kept on the charge, which came out of the balance; that is the whole of it.
    Keyed on the payment, so a webhook retried by Stripe cannot book it twice.
    """
    if stripe_fee_cents <= 0:
        return None
    currency = platform_currency().upper()
    entries = [
        (get_platform_account(db, ACCOUNT_STRIPE_FEES, currency), DEBIT, stripe_fee_cents),
        (get_platform_account(db, ACCOUNT_PLATFORM_CLEARING, currency), CREDIT, stripe_fee_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_LATE_PAYMENT_REFUNDED,
        entries=entries,
        idempotency_key=f"late_payment_refunded:{intent_id}",
        # An art order links its ledger rows; a ticket order passes None (the FK is to orders).
        order_id=order.id if ledger_order_id is ... else ledger_order_id,
        description=f"Late payment {intent_id} refunded for cancelled order {order.id}",
        commit=commit,
    )


def book_refund_fee_correction(db: Session, order_id, fee_cents: int, commit: bool = True):
    """Undo the fee credit a pre-BE-1 refund booked (scripts/fix_be1_refund_ledger.py).

        debit  stripe_fees         fee   (the fee was never returned; it is an expense again)
        credit platform_clearing   fee   (and it never came back into the Stripe balance)
    """
    entries = [
        (get_platform_account(db, ACCOUNT_STRIPE_FEES), DEBIT, fee_cents),
        (get_platform_account(db, ACCOUNT_PLATFORM_CLEARING), CREDIT, fee_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_REFUND_FEE_CORRECTION,
        entries=entries,
        idempotency_key=f"be1_fix:{order_id}",
        order_id=order_id,
        description=f"Correct refund fee booked as returned for order {order_id} (BE-1)",
        commit=commit,
    )


def book_ticket_order_paid(db: Session, order, host_id, stripe_fee_cents: int, commit: bool = True):
    """Book a paid ticket order.

        debit  platform_clearing   total - stripe_fee   (what landed in Stripe)
        debit  stripe_fees         stripe_fee
        credit seller_payable      subtotal - fee       (the host's share, held until the event)
        credit platform_revenue    fee                  (Studio 3's 8%, from the host's side)
        credit tax_payable         tax

    Buyers pay the ticket prices plus tax and nothing else (ticketing spec); Studio 3's fee
    comes out of what the host is owed, at the rate snapshotted on the order. The ledger rows
    carry no order_id — that column points at art orders — so the idempotency key is what
    ties them to the ticket order.
    """
    fee = commission_cents(order.subtotal_cents, order.fee_bps)
    currency = platform_currency().upper()
    entries = [
        (get_platform_account(db, ACCOUNT_PLATFORM_CLEARING, currency), DEBIT,
         order.total_cents - stripe_fee_cents),
        (get_platform_account(db, ACCOUNT_STRIPE_FEES, currency), DEBIT, stripe_fee_cents),
        (get_seller_account(db, host_id, currency), CREDIT, order.subtotal_cents - fee),
        (get_platform_account(db, ACCOUNT_PLATFORM_REVENUE, currency), CREDIT, fee),
        (get_platform_account(db, ACCOUNT_TAX_PAYABLE, currency), CREDIT, order.tax_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_TICKET_ORDER_PAID,
        entries=entries,
        idempotency_key=f"ticket_order_paid:{order.id}",
        order_id=None,
        description=f"Tickets paid for event {order.event_id} (ticket order {order.id})",
        commit=commit,
    )


def book_ticket_refund(db: Session, order, host_id, refund_id, *, subtotal_cents: int,
                       tax_cents: int, fee_cents: int, commit: bool = True):
    """Some or all of a ticket order paid back: the reverse of book_ticket_order_paid for
    that part.

        debit  seller_payable      subtotal - fee   (the host no longer earns it)
        debit  platform_revenue    fee              (nor does Studio 3)
        debit  tax_payable         tax
        credit platform_clearing   subtotal + tax   (it leaves the Stripe balance)

    Stripe keeps its fee, so the stripe_fees debit booked at payment stands: the same
    asymmetry as book_refund_issued (BE-1). Keyed on the refund, so a ticket order refunded a
    ticket at a time books each part once.
    """
    currency = platform_currency().upper()
    entries = [
        (get_seller_account(db, host_id, currency), DEBIT, subtotal_cents - fee_cents),
        (get_platform_account(db, ACCOUNT_PLATFORM_REVENUE, currency), DEBIT, fee_cents),
        (get_platform_account(db, ACCOUNT_TAX_PAYABLE, currency), DEBIT, tax_cents),
        (get_platform_account(db, ACCOUNT_PLATFORM_CLEARING, currency), CREDIT,
         subtotal_cents + tax_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_TICKET_REFUNDED,
        entries=entries,
        idempotency_key=f"ticket_refunded:{refund_id}",
        order_id=None,
        description=f"Tickets refunded on ticket order {order.id}",
        commit=commit,
    )


def book_host_fee_debt(db: Session, debt, commit: bool = True):
    """A host cancelled and owes the card fees Stripe kept on the refunded payments (spec:
    "the host pays the card processing fees").

        debit  host_receivable   fees   (the host owes them to us)
        credit stripe_fees       fees   (so they are no longer the platform's expense)
    """
    currency = platform_currency().upper()
    entries = [
        (get_platform_account(db, ACCOUNT_HOST_RECEIVABLE, currency), DEBIT, debt.amount_cents),
        (get_platform_account(db, ACCOUNT_STRIPE_FEES, currency), CREDIT, debt.amount_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_HOST_FEE_DEBT,
        entries=entries,
        idempotency_key=f"host_fee_debt:{debt.event_id}",
        description=f"Card fees owed by host {debt.host_id} for cancelled event {debt.event_id}",
        commit=commit,
    )


def book_event_payout(db: Session, payout, commit: bool = True):
    """The host's ticket money for one event leaving the platform.

        debit  seller_payable      owed        (we no longer owe it)
        credit platform_clearing   transferred (what went to their Stripe account)
        credit host_receivable     recovered   (card fees they owed, kept back)
    """
    currency = platform_currency().upper()
    entries = [
        (get_seller_account(db, payout.host_id, currency), DEBIT, payout.owed_cents),
        (get_platform_account(db, ACCOUNT_PLATFORM_CLEARING, currency), CREDIT, payout.amount_cents),
        (get_platform_account(db, ACCOUNT_HOST_RECEIVABLE, currency), CREDIT,
         payout.debt_recovered_cents),
    ]
    return ledger_service.post_transaction(
        db,
        txn_type=TXN_EVENT_PAYOUT,
        entries=entries,
        idempotency_key=f"event_payout:{payout.event_id}",
        description=f"Ticket payout to host {payout.host_id} for event {payout.event_id}",
        commit=commit,
    )
