"""A fake Stripe, plus real webhook signing.

Signature verification is deliberately NOT faked — `StripeStub.Webhook` delegates to the
real `stripe.Webhook`, and `stripe_signature` below computes a genuine HMAC. NFR-3 says
unsigned payloads must be rejected, and a stub that rubber-stamped them would leave the one
security property in this file untested.
"""
import hashlib
import hmac
import json
import time
import uuid

import stripe
from typing import Any, Optional

import stripe as real_stripe


def stripe_signature(payload: bytes, secret: str, timestamp: Optional[int] = None) -> str:
    """Build a `Stripe-Signature` header the real library will accept."""
    ts = timestamp if timestamp is not None else int(time.time())
    signed_payload = f"{ts}.".encode() + payload
    digest = hmac.new(secret.encode(), signed_payload, hashlib.sha256).hexdigest()
    return f"t={ts},v1={digest}"


def make_event(event_type: str, obj: dict, *, event_id: Optional[str] = None) -> dict:
    """A Stripe event envelope. `obj` is whatever `data.object` should contain."""
    return {
        "id": event_id or f"evt_{uuid.uuid4().hex[:24]}",
        "object": "event",
        "api_version": "2024-06-20",
        "created": int(time.time()),
        "type": event_type,
        "data": {"object": obj},
    }


def post_webhook(
    client,
    event: dict,
    *,
    secret: str = "whsec_test_primary",
    signature: Optional[str] = None,
    payload: Optional[bytes] = None,
):
    """POST an event to /api/payments/webhook with a valid signature by default.

    `signature` and `payload` are overridable so the negative cases (tampered body, wrong
    secret, missing header) can be expressed without rebuilding the request by hand.
    """
    body = payload if payload is not None else json.dumps(event).encode()
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["Stripe-Signature"] = signature
    elif signature is None and secret is not None:
        headers["Stripe-Signature"] = stripe_signature(body, secret)
    return client.post("/api/payments/webhook", data=body, headers=headers)


class _Namespace:
    """Maps attribute access onto the stub's bound methods (stripe.Transfer.create → ...)."""

    def __init__(self, **methods):
        self.__dict__.update(methods)


class StripeStub:
    """An in-memory Stripe.

    Records what was asked of it so tests can assert on call counts — "exactly one transfer
    was created" is the assertion most of the payout tests turn on.
    """

    def __init__(self) -> None:
        self.charges: dict[str, dict] = {}
        self.balance_transactions: dict[str, dict] = {}
        self.transfers: list[dict] = []
        self.refunds: list[dict] = []
        self.refund_error: Exception | None = None
        self.payment_intents: dict[str, dict] = {}
        self.accounts: dict[str, dict] = {}
        # What Connect onboarding actually sent to /v2, so tests can assert the
        # recipient configuration and the transfers capability were really requested.
        self.v2_account_requests: list[dict] = []
        self.v2_account_link_requests: list[dict] = []
        # Set to an exception to make the next Transfer.create raise, for the failure paths.
        self.transfer_error: Optional[Exception] = None
        self.customers: dict[str, dict] = {}
        self.setup_intents: dict[str, dict] = {}
        self.payment_methods: dict[str, dict] = {}
        self.detached: list[str] = []
        self.captures: list[dict] = []
        self.cancelled_intents: list[str] = []
        # Intent ids whose capture must fail. Keyed per intent rather than a single flag so a
        # cascade test can decline one bidder's card and let the next one through, which is
        # the whole behaviour under test.
        self.capture_failures: set[str] = set()
        # Phase 7a: cards that decline an off-session charge, and every charge made.
        self.declined_methods: set[str] = set()
        # Or decline one kind of charge only (metadata "kind"), e.g. an auction's balance.
        self.declined_kinds: set[str] = set()
        self.charged: list[dict] = []
        # What Stripe "charges" on a capture, so the ledger's fee leg has something real.
        self.capture_fee_cents: int = 0

        self.Webhook = real_stripe.Webhook  # real verification, on purpose
        # construct_event catches stripe.error.SignatureVerificationError by name, so the
        # stub has to expose the genuine exception module, not a lookalike.
        self.error = real_stripe.error
        self.Transfer = _Namespace(create=self._transfer_create, list=self._transfer_list)
        self.Refund = _Namespace(create=self._refund_create)
        self.Charge = _Namespace(retrieve=self._charge_retrieve)
        self.BalanceTransaction = _Namespace(retrieve=self._balance_transaction_retrieve)
        self.PaymentIntent = _Namespace(
            create=self._payment_intent_create,
            retrieve=self._payment_intent_retrieve,
            capture=self._payment_intent_capture,
            cancel=self._payment_intent_cancel,
        )
        self.Customer = _Namespace(create=self._customer_create)
        self.SetupIntent = _Namespace(create=self._setup_intent_create)
        self.EphemeralKey = _Namespace(create=self._ephemeral_key_create)
        self.PaymentMethod = _Namespace(
            list=self._payment_method_list,
            retrieve=self._payment_method_retrieve,
            detach=self._payment_method_detach,
        )
        self.Account = _Namespace(
            create=self._account_create,
            retrieve=self._account_retrieve,
            create_login_link=self._account_login_link,
        )
        self.AccountLink = _Namespace(create=self._account_link_create)
        # Accounts v2: reached as client.v2.core.accounts.create(...). Connect onboarding is
        # the only caller; everything else still goes through the v1 namespaces above.
        self.v2 = _Namespace(core=_Namespace(
            accounts=_Namespace(create=self._v2_account_create),
            account_links=_Namespace(create=self._v2_account_link_create),
        ))

    # -- seeding -------------------------------------------------------------------------

    def add_charge(self, charge_id: str, *, fee_cents: int = 0, amount_cents: int = 0,
                   expand_balance_transaction: bool = True) -> dict:
        """Register a charge and its balance transaction.

        `expand_balance_transaction=False` stores the balance transaction as a bare id
        string instead of a nested object, which is the other shape Stripe returns and the
        one that forces `_stripe_fee_for_charge` down its retrieve branch.
        """
        bt_id = f"txn_{uuid.uuid4().hex[:24]}"
        bt = {"id": bt_id, "fee": fee_cents, "amount": amount_cents}
        self.balance_transactions[bt_id] = bt
        charge = {
            "id": charge_id,
            "amount": amount_cents,
            # Real charges always carry this. Leaving it out let a test assert a full refund
            # against a payload that did not actually say one had happened.
            "amount_refunded": 0,
            "balance_transaction": bt if expand_balance_transaction else bt_id,
        }
        self.charges[charge_id] = charge
        return charge

    def fail_capture(self, intent_id: str) -> None:
        """Make the capture of this intent raise, as a declined card does."""
        self.capture_failures.add(intent_id)

    def transfers_for(self, order_id) -> list[dict]:
        return [t for t in self.transfers if t.get("transfer_group") == f"order_{order_id}"]

    # -- API surface ---------------------------------------------------------------------

    def _transfer_create(self, **kwargs) -> dict:
        if self.transfer_error is not None:
            error, self.transfer_error = self.transfer_error, None
            raise error
        transfer = {
            "id": f"tr_{uuid.uuid4().hex[:24]}",
            "amount": kwargs.get("amount", 0),
            "currency": kwargs.get("currency", "usd"),
            "destination": kwargs.get("destination"),
            "transfer_group": kwargs.get("transfer_group"),
            "source_transaction": kwargs.get("source_transaction"),
            "metadata": kwargs.get("metadata", {}),
        }
        self.transfers.append(transfer)
        return transfer

    def _transfer_list(self, **kwargs) -> dict[str, Any]:
        group = kwargs.get("transfer_group")
        found = [t for t in self.transfers if group is None or t.get("transfer_group") == group]
        return {"object": "list", "data": found}

    def _refund_create(self, **kwargs) -> dict:
        # Set to an exception to make the next Refund.create raise, for the failure paths.
        if self.refund_error is not None:
            error, self.refund_error = self.refund_error, None
            raise error
        refund = {
            "id": f"re_{uuid.uuid4().hex[:24]}",
            "charge": kwargs.get("charge"),
            "payment_intent": kwargs.get("payment_intent"),
            "amount": kwargs.get("amount"),
            "reason": kwargs.get("reason"),
            "status": "succeeded",
        }
        self.refunds.append(refund)
        return refund

    def _charge_retrieve(self, charge_id, **kwargs) -> dict:
        if charge_id not in self.charges:
            raise real_stripe.error.InvalidRequestError(  # type: ignore[attr-defined]
                f"No such charge: {charge_id}", param="id"
            )
        return self.charges[charge_id]

    def _balance_transaction_retrieve(self, bt_id, **kwargs) -> dict:
        return self.balance_transactions[bt_id]

    def _payment_intent_create(self, **kwargs) -> dict:
        # Stripe refuses these two together, and this stub used to accept them — so the
        # hold tests passed against a call the real API rejected every time, and bidding
        # was broken in production with a green suite. A stub that is more permissive than
        # the thing it stands in for tests nothing.
        if kwargs.get("off_session") and kwargs.get("setup_future_usage"):
            raise stripe.error.InvalidRequestError(
                "You cannot confirm with `off_session=true` when `setup_future_usage` is "
                "also set on the PaymentIntent.",
                param="setup_future_usage",
            )

        # A manual-capture intent confirmed off-session is an authorisation, and Stripe
        # reports it as requires_capture. Anything else means the hold did not take, which is
        # the branch holds_service treats as a failure — so getting this right is what makes
        # the hold tests exercise the real path.
        manual = kwargs.get("capture_method") == "manual" and kwargs.get("confirm")
        # Phase 7a: an auction winner's saved card charged off-session at close. Succeeds
        # (with a real charge and fee) unless the test declined that card.
        if kwargs.get("confirm") and kwargs.get("off_session") and not manual:
            method = kwargs.get("payment_method")
            kind = (kwargs.get("metadata") or {}).get("kind")
            if method in self.declined_methods or kind in self.declined_kinds:
                raise real_stripe.error.CardError(  # type: ignore[attr-defined]
                    "Your card was declined.", param=None, code="card_declined"
                )
            charge = self.add_charge(f"ch_{uuid.uuid4().hex[:24]}", fee_cents=self.capture_fee_cents,
                                     amount_cents=kwargs.get("amount") or 0)
            # An id, as Stripe returns it unexpanded: callers retrieve the charge for its fee.
            intent = {"id": f"pi_{uuid.uuid4().hex[:24]}", "amount": kwargs.get("amount"),
                      "status": "succeeded", "latest_charge": charge["id"],
                      "metadata": kwargs.get("metadata", {}), "payment_method": method}
            self.payment_intents[intent["id"]] = intent
            self.charged.append({"payment_method": method, "amount": kwargs.get("amount"),
                                 "metadata": kwargs.get("metadata", {})})
            return intent
        intent = {
            "id": f"pi_{uuid.uuid4().hex[:24]}",
            "client_secret": f"pi_secret_{uuid.uuid4().hex[:16]}",
            "amount": kwargs.get("amount"),
            "currency": kwargs.get("currency", "usd"),
            "status": "requires_capture" if manual else "requires_payment_method",
            "transfer_group": kwargs.get("transfer_group"),
            "metadata": kwargs.get("metadata", {}),
            # Recorded so tests can assert which methods a checkout offers.
            "payment_method_types": kwargs.get("payment_method_types"),
            "automatic_payment_methods": kwargs.get("automatic_payment_methods"),
        }
        if manual:
            charge = self.add_charge(
                f"ch_{uuid.uuid4().hex[:24]}",
                fee_cents=self.capture_fee_cents,
                amount_cents=kwargs.get("amount") or 0,
            )
            # capture_before is what the refresh sweep reads to decide a hold is about to
            # lapse; without it every hold looks like it lasts forever.
            charge["payment_method_details"] = {
                "card": {"capture_before": int(time.time()) + 7 * 24 * 3600}
            }
            intent["latest_charge"] = charge
        self.payment_intents[intent["id"]] = intent
        return intent

    def _payment_intent_capture(self, intent_id, **kwargs) -> dict:
        if intent_id in self.capture_failures:
            raise real_stripe.error.CardError(  # type: ignore[attr-defined]
                "Your card was declined.", param=None, code="card_declined"
            )
        intent = self.payment_intents.get(intent_id)
        if intent is None:
            # A hold created by a factory has no intent here. Synthesise one rather than
            # failing: the test's subject is the cascade, not the stub's bookkeeping.
            intent = {"id": intent_id, "amount": kwargs.get("amount_to_capture")}
            self.payment_intents[intent_id] = intent
        if "latest_charge" not in intent:
            intent["latest_charge"] = self.add_charge(
                f"ch_{uuid.uuid4().hex[:24]}",
                fee_cents=self.capture_fee_cents,
                amount_cents=kwargs.get("amount_to_capture") or 0,
            )
        intent["status"] = "succeeded"
        self.captures.append({"id": intent_id, "amount": kwargs.get("amount_to_capture")})
        return intent

    def _payment_intent_cancel(self, intent_id, **kwargs) -> dict:
        self.cancelled_intents.append(intent_id)
        intent = self.payment_intents.setdefault(intent_id, {"id": intent_id})
        intent["status"] = "canceled"
        return intent

    def add_card(self, customer_id: str, *, last4: str = "4242") -> dict:
        """Vault a card against a customer, as a completed SetupIntent would."""
        method = {
            "id": f"pm_{uuid.uuid4().hex[:16]}",
            "customer": customer_id,
            "type": "card",
            "card": {"brand": "visa", "last4": last4, "exp_month": 12, "exp_year": 2030},
        }
        self.payment_methods[method["id"]] = method
        return method

    def _setup_intent_create(self, **kwargs) -> dict:
        intent = {
            "id": f"seti_{uuid.uuid4().hex[:16]}",
            "client_secret": f"seti_secret_{uuid.uuid4().hex[:16]}",
            "customer": kwargs.get("customer"),
            "usage": kwargs.get("usage"),
            "status": "requires_payment_method",
        }
        self.setup_intents[intent["id"]] = intent
        return intent

    def _ephemeral_key_create(self, **kwargs) -> dict:
        return {
            "id": f"ephkey_{uuid.uuid4().hex[:16]}",
            "secret": f"ek_test_{uuid.uuid4().hex[:24]}",
            "associated_objects": [{"type": "customer", "id": kwargs.get("customer")}],
        }

    def _payment_method_list(self, **kwargs) -> dict:
        customer = kwargs.get("customer")
        return {
            "object": "list",
            "data": [
                m for m in self.payment_methods.values() if m.get("customer") == customer
            ],
        }

    def _payment_method_retrieve(self, payment_method_id, **kwargs) -> dict:
        if payment_method_id not in self.payment_methods:
            raise real_stripe.error.InvalidRequestError(  # type: ignore[attr-defined]
                f"No such PaymentMethod: {payment_method_id}", param="id"
            )
        return self.payment_methods[payment_method_id]

    def _payment_method_detach(self, payment_method_id, **kwargs) -> dict:
        method = self.payment_methods.get(payment_method_id)
        if method is not None:
            method["customer"] = None
            self.detached.append(payment_method_id)
        return method or {"id": payment_method_id}

    def _customer_create(self, **kwargs) -> dict:
        customer = {"id": f"cus_{uuid.uuid4().hex[:16]}", "email": kwargs.get("email")}
        self.customers[customer["id"]] = customer
        return customer

    def _payment_intent_retrieve(self, intent_id, **kwargs) -> dict:
        return self.payment_intents[intent_id]

    def _account_create(self, **kwargs) -> dict:
        account = {
            "id": f"acct_{uuid.uuid4().hex[:16]}",
            "charges_enabled": False,
            "payouts_enabled": False,
            "details_submitted": False,
        }
        self.accounts[account["id"]] = account
        return account

    def _account_retrieve(self, account_id, **kwargs) -> dict:
        return self.accounts.get(
            account_id,
            # An onboarded recipient account: transfers active, but charges_enabled false,
            # because we never request a charge capability. That combination is exactly what
            # payouts_ready() has to get right.
            {"id": account_id, "charges_enabled": False, "payouts_enabled": True,
             "details_submitted": True, "capabilities": {"transfers": "active"}},
        )

    def _account_login_link(self, account_id, **kwargs) -> dict:
        return {"url": f"https://connect.stripe.test/login/{account_id}"}

    def _account_link_create(self, **kwargs) -> dict:
        return {"url": "https://connect.stripe.test/onboarding", "expires_at": 1_800_000_000}

    def _v2_account_create(self, params, options=None) -> _Namespace:
        """Records the request so tests can assert what was actually asked of Stripe."""
        self.v2_account_requests.append({"params": params, "options": options or {}})
        account_id = f"acct_{uuid.uuid4().hex[:16]}"
        # A freshly created account has completed nothing yet.
        self.accounts[account_id] = {
            "id": account_id, "charges_enabled": False, "payouts_enabled": False,
            "details_submitted": False, "capabilities": {"transfers": "inactive"},
            "requirements": {"currently_due": ["individual.first_name"],
                             "disabled_reason": "requirements.past_due"},
        }
        return _Namespace(id=account_id, applied_configurations=["recipient"])

    def _v2_account_link_create(self, params, options=None) -> _Namespace:
        self.v2_account_link_requests.append(params)
        # RFC 3339, as the real v2 API returns — the controller must convert it.
        return _Namespace(
            url="https://connect.stripe.test/v2/onboarding",
            expires_at="2026-09-21T09:34:10.000Z",
        )
