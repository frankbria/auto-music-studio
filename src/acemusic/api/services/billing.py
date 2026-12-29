"""Subscription billing via Stripe (US-26.3).

**Stripe is the system of record; the user document is a read-model of it.** Every
tier check in the app reads ``user.subscription_tier``, and that read happens on nearly
every request — the sidebar polls balance and tier on each page. Asking Stripe for the
answer would put a network call in the hottest path in the platform, so instead the
webhook handler writes Stripe's answer onto the user and the reads stay local.

That choice is what makes two of the acceptance criteria fall out rather than needing
machinery:

- **Cancelling keeps Pro until the period ends (AC2).** Stripe leaves the subscription
  ``active`` with ``cancel_at_period_end`` set until the period actually elapses, then
  sends ``customer.subscription.deleted``. Nothing here has to notice an expiry date —
  no scheduler, no nightly sweep.
- **A failed payment gets a grace period (AC3).** ``past_due`` maps to Pro, so the
  musician keeps what they paid for while Stripe's retry schedule runs. Only the
  terminal states downgrade. Re-implementing dunning here would be a second retry clock
  that could disagree with the one actually charging the card.

Like the other service modules this raises plain exceptions, never ``HTTPException``.
"""

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import Any

import stripe

from ..models import BillingEvent, User
from ..settings import ApiSettings
from . import credits as credits_service, tiers

logger = logging.getLogger(__name__)


class BillingNotConfigured(RuntimeError):
    """Stripe credentials are absent, so billing cannot be used."""


class BillingError(RuntimeError):
    """Stripe rejected a request, or returned something unusable."""


class AlreadySubscribed(RuntimeError):
    """This account already has a live subscription, so a second checkout would double-bill."""


#: Statuses the musician has effectively paid for.
#:
#: ``past_due`` is here on purpose and is the whole of AC3: the first charge failed and
#: Stripe is retrying, which is not the same as refusing to pay. ``unpaid`` is Stripe's
#: state *after* the retries are exhausted, and that one downgrades.
PAID_STATUSES = frozenset({"active", "trialing", "past_due"})


#: Credit top-up packs (US-26.4). Priced per credit at 10c / 9c / 8c — a mild bulk
#: discount, and deliberately dearer than the Pro plan's implied rate so a top-up never
#: undercuts subscribing. Amounts are in cents, like everything Stripe reports.
#:
#: The price is defined here rather than read back from Stripe so a misconfigured Price
#: cannot silently sell 250 credits for the 50-credit fee. Stripe is told the amount; it
#: is not asked for it.
CREDIT_PACKS = {
    "50": {"credits": 50.0, "amount_cents": 500},
    "100": {"credits": 100.0, "amount_cents": 900},
    "250": {"credits": 250.0, "amount_cents": 2000},
}

#: #695: what each paid plan costs, in major units. Stripe holds the authoritative Price; these are what the
#: billing page shows, and must match the Prices configured in each deployment.
PLAN_PRICES: dict[str, dict[str, float]] = {
    tiers.PRO: {"month": 24.0, "year": 228.0},
    tiers.ENTERPRISE: {"month": 99.0, "year": 998.0},
}
#: Metadata key naming the plan on a subscription Checkout session, read back on the webhook.
PLAN_METADATA_KEY = "acemusic_plan"

#: Metadata key naming the pack on a one-off Checkout session, read back on the webhook.
PACK_METADATA_KEY = "acemusic_credit_pack"


def tier_for_status(status: str | None, paid_tier: str = tiers.PRO) -> str:
    """The tier a subscription in ``status`` is worth: ``paid_tier`` while it is paid, free otherwise.

    Fails closed, matching :func:`tiers.normalise`: a status this code has never heard
    of yields the free tier. Stripe can add statuses without asking us, and the safe
    reading of an unknown one is "not paid".
    """
    return paid_tier if status in PAID_STATUSES else tiers.FREE


def subscription_plan(subscription: dict[str, Any], price_tiers: dict[str, str] | None) -> str | None:
    """The plan a subscription's Price is for (#695), or None when its Price isn't one configured here.

    Read from the Price, not from metadata: a plan change in the billing portal swaps the Price and leaves the
    checkout's metadata behind.
    """
    known = price_tiers or {}
    for price in _subscription_prices(subscription):
        if price in known:
            return known[price]
    return None


def _subscription_prices(subscription: dict[str, Any]) -> list[str | None]:
    items = (subscription.get("items") or {}).get("data") or []
    return [(item.get("price") or {}).get("id") for item in items]


def _timestamp(value: Any) -> datetime | None:
    """A Stripe unix timestamp as an aware datetime, or ``None``.

    Tolerant by design. A malformed or missing timestamp must not raise: this runs
    inside the webhook handler, and an exception there is a non-2xx, which makes Stripe
    redeliver the event on a schedule that will not fix bad data.
    """
    if value is None:
        return None
    try:
        return datetime.fromtimestamp(int(value), tz=timezone.utc)
    except (TypeError, ValueError, OSError, OverflowError):
        logger.warning("billing: unusable timestamp %r", value)
        return None


def _as_utc(value: datetime | None) -> datetime | None:
    """Make a stored datetime comparable with a fresh one.

    MongoDB hands back naive datetimes, and comparing naive with aware raises. Same
    normalisation ``credits.apply_monthly_reset`` already does for ``created_at``.
    """
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def subscription_fields(
    subscription: dict[str, Any], price_tiers: dict[str, str] | None = None, unknown_price_tier: str = tiers.PRO
) -> dict[str, Any]:
    """Map a Stripe subscription object onto the user fields that mirror it.

    Returned as a plain dict rather than applied in place so the mapping stays pure and
    testable without a database — it is the part that decides who has Pro, so it is the
    part worth testing hardest.
    """
    status = subscription.get("status")
    return {
        "stripe_subscription_id": subscription.get("id"),
        "subscription_status": status,
        "subscription_tier": tier_for_status(
            status, subscription_plan(subscription, price_tiers) or unknown_price_tier
        ),
        "subscription_current_period_end": _timestamp(_current_period_end(subscription)),
        "subscription_cancel_at_period_end": bool(subscription.get("cancel_at_period_end")),
    }


def _current_period_end(subscription: dict[str, Any]) -> int | None:
    """Since Stripe API 2025-03-31.basil the period lives on the subscription's items (#646). Items with different
    billing anchors can end apart, and access runs until the last of them."""
    items = (subscription.get("items") or {}).get("data") or []
    return max((item["current_period_end"] for item in items if item.get("current_period_end")), default=None)


def _invoice_period_end(invoice: dict[str, Any]) -> int | None:
    """The latest period end among the lines an invoice charged for: the end of the period it paid for.

    Proration and credit lines are skipped: on an annual-to-monthly switch the credit for unused annual time keeps the
    old annual end, which would otherwise win.
    """
    lines = (invoice.get("lines") or {}).get("data") or []
    return max((line["period"]["end"] for line in lines if _is_period_charge(line)), default=None)


def _is_period_charge(line: dict[str, Any]) -> bool:
    item = ((line.get("parent") or {}).get("subscription_item_details")) or {}
    prorated = line.get("proration") or item.get("proration")
    return bool((line.get("period") or {}).get("end")) and not prorated and (line.get("amount") or 0) >= 0


def invoice_subscription_id(invoice: dict[str, Any]) -> str | None:
    """Since Stripe API 2025-03-31.basil an invoice names its subscription under ``parent`` (#646)."""
    details = (invoice.get("parent") or {}).get("subscription_details") or {}
    return details.get("subscription")


def _client(settings: ApiSettings) -> stripe.StripeClient:
    """A configured Stripe client, or a clear refusal.

    The seam every outbound call goes through, so tests can substitute it and a
    Stripe-less deployment gets one obvious error instead of an ``AuthenticationError``
    from deep inside the SDK.
    """
    if not settings.stripe_enabled:
        raise BillingNotConfigured(
            "Stripe is not configured. Set ACEMUSIC_API_STRIPE_SECRET_KEY, "
            "ACEMUSIC_API_STRIPE_WEBHOOK_SECRET and ACEMUSIC_API_STRIPE_PRICE_ID_PRO."
        )
    return stripe.StripeClient(settings.stripe_secret_key)


async def _persist_user_fields(user: User, **fields: Any) -> None:
    """Write just the named fields of ``user`` back.

    Not ``save()``: Beanie replaces the whole document from the in-memory model (no state
    management on ``User``), and since #111 another request can be ``$push``ing an OAuth
    identity onto that same document. A whole-document write here would revert the link and
    silently lock the musician out of that sign-in provider.

    :func:`ensure_customer` has the widest window — a Stripe round-trip sits between the
    fetch and the write — but every handler in this module holds a ``User`` across at least
    one ``await``.
    """
    await User.get_pymongo_collection().update_one({"_id": user.id}, {"$set": fields})


async def ensure_customer(user: User, settings: ApiSettings) -> str:
    """This user's Stripe customer id, creating one on first use.

    Persisted on the user so a musician never ends up with two customer records — which
    would split their billing history in Stripe's dashboard and make a refund land on
    the wrong one.
    """
    if user.stripe_customer_id:
        return user.stripe_customer_id

    client = _client(settings)
    # ``idempotency_key`` is what actually makes this race-safe. Two concurrent checkout
    # clicks (two tabs, a double-click) both reach here with no customer id; without the
    # key each would create a *different* Stripe customer, and the loser's checkout would
    # complete against an orphaned customer that no webhook could map back to a user — a
    # musician who paid and stayed free. With it, Stripe returns the same customer to
    # both. Raised in review on PR #420.
    #
    # ``to_thread`` because the Stripe SDK is synchronous: called directly it would block
    # the event loop for the whole round-trip, stalling every other request.
    customer = await asyncio.to_thread(
        lambda: client.customers.create(
            params={
                "email": user.email,
                "name": user.display_name or user.name,
                # Lets an operator go from a Stripe dashboard row back to a platform
                # user without a lookup table.
                "metadata": {"user_id": str(user.id)},
            },
            options={"idempotency_key": f"acemusic-customer-{user.id}"},
        )
    )
    user.stripe_customer_id = customer.id
    await _persist_user_fields(user, stripe_customer_id=customer.id)
    return customer.id


async def create_checkout_session(user: User, settings: ApiSettings, plan: str = "pro", interval: str = "month") -> str:
    """Start a ``plan`` subscription billed every ``interval`` (#695); returns the URL to send the musician to.

    The tier is *not* granted here. It is granted when
    ``checkout.session.completed`` arrives, because a session that is created is not a
    session that is paid — a musician who reaches the Stripe page and closes the tab
    must not come back to Pro.

    Refuses outright if the account already has a live subscription. A subscription-mode
    Checkout session creates a **new** subscription against the customer; it does not
    update the existing one, so a stale tab or a direct POST would leave the musician
    paying twice. Changing an existing plan is the portal's job, and this is the only
    place in the platform that can cause a double charge.
    """
    # Keyed on the **effective tier**, not on ``subscription_status``. Raised in review
    # on PR #420: a late ``invoice.payment_failed`` for a long-dead subscription sets
    # ``past_due``, which is a paid status — so a status-keyed guard would refuse a
    # churned musician checkout forever, waiting on a subscription event they will never
    # generate again. The tier is what they actually have, and it is what may not be
    # paid for twice.
    if user.stripe_subscription_id and tiers.is_paid(user.subscription_tier):
        raise AlreadySubscribed(
            "This account already has an active subscription. Use the billing portal to change or cancel it."
        )

    price = settings.stripe_price_id(plan, interval)
    if not price:
        raise BillingNotConfigured(f"The {plan} plan isn't available billed every {interval}.")
    customer_id = await ensure_customer(user, settings)
    client = _client(settings)
    session = await asyncio.to_thread(
        lambda: client.checkout.sessions.create(
            params=_managed(
                {
                    "mode": "subscription",
                    "customer": customer_id,
                    "line_items": [{"price": price, "quantity": 1}],
                    "success_url": settings.stripe_success_url,
                    "cancel_url": settings.stripe_cancel_url,
                    # Read back by checkout.session.completed to grant the plan paid for.
                    "metadata": {PLAN_METADATA_KEY: plan},
                    # Lets an operator trace a Stripe subscription back to a platform user.
                    # Proration on a *plan change* is the portal's job — this path only ever
                    # creates a first subscription, per the guard above.
                    "subscription_data": {"metadata": {"user_id": str(user.id), PLAN_METADATA_KEY: plan}},
                },
                settings,
            )
        )
    )
    if not session.url:
        raise BillingError("Stripe returned a checkout session with no URL.")
    return session.url


def _managed(params: dict[str, Any], settings: ApiSettings) -> dict[str, Any]:
    """``params`` with Stripe Managed Payments switched on when the deployment uses it.

    Managed Payments refuses the tax, payment-method, customer-update and invoicing parameters it controls, so the
    sessions built here must not send them.
    """
    return params | ({"managed_payments": {"enabled": True}} if settings.stripe_managed_payments else {})


#: Stripe's tax code for software as a service (business use), the same as the plan products and the account
#: default, so a pack is taxed like the plans. Managed Payments needs one on every product, and a top-up pack's
#: product is built inline.
TOPUP_TAX_CODE = "txcd_10103000"


def _pack_tax_code(settings: ApiSettings) -> dict[str, str]:
    return {"tax_code": TOPUP_TAX_CODE} if settings.stripe_managed_payments else {}


async def create_topup_session(user: User, pack_id: str, settings: ApiSettings) -> str:
    """Buy a credit pack: a **one-off** charge, not a subscription.

    ``mode="payment"`` rather than ``"subscription"`` — a top-up must not create a
    recurring charge, and it is available to free-tier musicians too, which is the point
    of the story.

    No ``AlreadySubscribed`` guard here: unlike the Pro checkout, buying a second pack is
    a legitimate thing to want, and each purchase is independent.
    """
    pack = CREDIT_PACKS.get(pack_id)
    if pack is None:
        raise BillingError(f"Unknown credit pack {pack_id!r}.")

    customer_id = await ensure_customer(user, settings)
    client = _client(settings)
    session = await asyncio.to_thread(
        lambda: client.checkout.sessions.create(
            params=_managed(
                {
                    "mode": "payment",
                    "customer": customer_id,
                    "line_items": [
                        {
                            # Priced inline rather than by Price id, so the credits granted
                            # and the money taken are defined in the same place and cannot
                            # drift apart in a dashboard.
                            "price_data": {
                                "currency": "usd",
                                "unit_amount": pack["amount_cents"],
                                "product_data": {"name": f"{int(pack['credits'])} Auto Music Studio credits"}
                                | _pack_tax_code(settings),
                            },
                            "quantity": 1,
                        }
                    ],
                    "success_url": settings.stripe_success_url,
                    "cancel_url": settings.stripe_cancel_url,
                    # Read back on checkout.session.completed. The webhook must not infer the
                    # pack from the amount — a coupon or a currency change would then grant
                    # the wrong number of credits.
                    "metadata": {PACK_METADATA_KEY: pack_id, "user_id": str(user.id)},
                },
                settings,
            )
        )
    )
    if not session.url:
        raise BillingError("Stripe returned a checkout session with no URL.")
    return session.url


async def create_portal_session(user: User, settings: ApiSettings, return_url: str | None = None) -> str:
    """A Stripe Billing Portal URL: update card, cancel, view invoices.

    Deliberately not rebuilt in our own UI. Card details would drag this platform into
    PCI scope, and cancellation/proration rules are Stripe's to enforce — a hand-rolled
    version of either is a liability, not a feature.
    """
    if not user.stripe_customer_id:
        raise BillingError("This account has no billing profile yet — subscribe first.")

    client = _client(settings)
    session = await asyncio.to_thread(
        lambda: client.billing_portal.sessions.create(
            params={
                "customer": user.stripe_customer_id,
                "return_url": return_url or settings.stripe_success_url,
            }
        )
    )
    if not session.url:
        raise BillingError("Stripe returned a portal session with no URL.")
    return session.url


def verify_webhook(payload: bytes, signature: str | None, settings: ApiSettings) -> dict[str, Any]:
    """Parse and authenticate a webhook delivery.

    Uses the SDK's ``construct_event`` rather than a hand-rolled HMAC: it does a
    constant-time comparison and enforces a timestamp tolerance, which is what stops a
    captured request being replayed later. This endpoint mutates subscription tiers
    while unauthenticated, so it is the one place in the codebase not to be inventive.
    """
    if not settings.stripe_webhook_secret:
        raise BillingNotConfigured("Stripe webhook secret is not configured.")
    if not signature:
        raise BillingError("Missing Stripe-Signature header.")
    try:
        stripe.Webhook.construct_event(payload, signature, settings.stripe_webhook_secret)
    except ValueError as exc:
        raise BillingError("Malformed webhook payload.") from exc
    except stripe.SignatureVerificationError as exc:
        raise BillingError("Webhook signature verification failed.") from exc

    # Re-parse the (now authenticated) bytes into plain dicts rather than handing the
    # SDK's StripeObject around: it is not a plain mapping — ``dict()`` on it raises —
    # and every handler below wants ordinary ``.get()`` semantics. One extra parse of a
    # small body is cheaper than coupling the state machine to the SDK's object model.
    return json.loads(payload)


def _is_stale_invoice(user: User, occurred_at: datetime | None) -> bool:
    """Whether this invoice event predates the invoice state already applied.

    A separate watermark from :func:`_is_stale`, deliberately. Sharing one would let an
    invoice advance it and then drop a legitimate subscription event stamped a moment
    earlier — trading this cosmetic bug for an entitlement one.
    """
    last = _as_utc(user.invoice_synced_at)
    return bool(occurred_at and last and occurred_at < last)


def _is_stale(user: User, occurred_at: datetime | None) -> bool:
    """Whether this event predates the state already applied for ``user``.

    Stripe does not guarantee ordering, and every handler here applies its state change
    *before* the idempotency row is written (so a crash between the two cannot lose an
    entitlement). That ordering is only safe while each mutation is idempotent **with
    respect to newer state** — which is what this check provides. Used by every handler
    that stamps ``subscription_synced_at``, including the one that grants Pro.
    """
    last_sync = _as_utc(user.subscription_synced_at)
    return bool(occurred_at and last_sync and occurred_at < last_sync)


async def _user_for_customer(customer_id: str | None) -> User | None:
    if not customer_id:
        return None
    return await User.find_one(User.stripe_customer_id == customer_id)


_PACK_LINE = re.compile(r"(\d+) Auto Music Studio credits")


def _one_off_description(invoice: dict[str, Any]) -> str:
    """A one-off invoice is a credit pack (US-26.4): name it from its line item, which carries the pack's product name."""
    for line in (invoice.get("lines") or {}).get("data") or []:
        match = _PACK_LINE.search(line.get("description") or "")
        if match:
            return f"Credit pack, {match.group(1)} credits"
    return "Credit pack"


async def _record_event(
    user: User,
    event_id: str,
    event_type: str,
    invoice: dict[str, Any] | None = None,
    description: str | None = None,
) -> bool:
    """Append one billing-history row. False if this event was already recorded.

    The unique index on ``stripe_event_id`` is the idempotency guard — Stripe's delivery
    contract is at-least-once, so a duplicate is expected traffic, not an error worth
    logging loudly.

    **Called after the state change, never before.** Recording first would open a window
    where a crash between the insert and the user write loses the entitlement change
    permanently: the redelivery would hit the unique index, report "duplicate", and skip
    the mutation that never happened. Applying first is safe because every state change
    here is idempotent — setting the tier to pro twice is setting it once — while this
    insert is the thing that must happen at most once. (A transaction would also work,
    but needs a replica set, which a single-node deployment does not have.)
    """
    invoice = invoice or {}
    try:
        await BillingEvent(
            user_id=user.id,
            stripe_event_id=event_id,
            event_type=event_type,
            # Explicit None check, not ``or``: a fully-discounted invoice has
            # ``amount_paid == 0``, and ``0 or amount_due`` would show the pre-discount
            # figure as though it had been charged. Raised in review on PR #420.
            amount_cents=(
                invoice["amount_paid"] if invoice.get("amount_paid") is not None else invoice.get("amount_due")
            ),
            currency=invoice.get("currency"),
            status=invoice.get("status"),
            description=invoice.get("description") or description or event_type,
            invoice_url=invoice.get("hosted_invoice_url"),
        ).insert()
    except Exception as exc:  # duplicate key -> already handled
        if "duplicate key" in str(exc).lower() or "E11000" in str(exc):
            logger.info("billing: event %s already recorded, skipping", event_id)
            return False
        raise
    return True


async def handle_event(event: dict[str, Any], price_tiers: dict[str, str] | None = None) -> str:
    """Apply one verified Stripe event. Returns a short outcome for logging/tests.

    Unknown event types are *ignored*, not rejected: Stripe sends whatever the endpoint
    is subscribed to plus anything added later, and a 4xx on an event we simply do not
    care about would put it into a retry loop forever.
    """
    event_id = event.get("id") or ""
    event_type = event.get("type") or ""
    obj = (event.get("data") or {}).get("object") or {}
    # Stripe stamps every event; used below to reject a stale one that arrives late.
    occurred_at = _timestamp(event.get("created"))

    if event_type == "checkout.session.completed":
        return await _handle_checkout_completed(event_id, event_type, obj, occurred_at)
    if event_type in ("customer.subscription.updated", "customer.subscription.deleted"):
        return await _handle_subscription_change(event_id, event_type, obj, occurred_at, price_tiers)
    if event_type in ("invoice.paid", "invoice.payment_failed"):
        return await _handle_invoice(event_id, event_type, obj, occurred_at)
    if event_type == "charge.refunded":
        return await _handle_charge_refunded(event_id, event_type, obj)

    logger.info("billing: ignoring unhandled event type %s", event_type)
    return "ignored"


async def _handle_checkout_completed(
    event_id: str,
    event_type: str,
    session: dict[str, Any],
    occurred_at: datetime | None = None,
) -> str:
    """Checkout paid — link the subscription and grant Pro (AC1).

    Stamps the ordering watermark as well. Raised in review on PR #420: without it the
    guard in :func:`_handle_subscription_change` compares the first subscription event
    against ``None`` and lets it through whatever its timestamp says — so an
    ``incomplete`` snapshot generated *before* this checkout could still land after it
    and undo the grant. The window it protects is precisely the one where a musician has
    just paid.
    """
    user = await _user_for_customer(session.get("customer"))
    if user is None:
        logger.warning("billing: checkout for unknown customer %r", session.get("customer"))
        return "unknown_customer"

    # A credit top-up (US-26.4) rides the same event as a subscription checkout, so the
    # metadata is what tells them apart. Branching on it FIRST matters: without this a
    # paid credit pack would fall through and grant Pro, which is the most expensive
    # possible way to misread a webhook.
    pack_id = (session.get("metadata") or {}).get(PACK_METADATA_KEY)
    if pack_id:
        return await _handle_topup(event_id, event_type, user, pack_id, session.get("payment_intent"))

    # Raised in review on PR #420. This handler stamped the watermark without reading it
    # back, which made it the one place the ordering guard did not protect — and the one
    # place that *grants* Pro. Because the state change deliberately runs before the
    # idempotency row is written, a Stripe redelivery (or an operator clicking "Resend"
    # in the dashboard) of an old checkout event would re-grant Pro to a musician who had
    # since cancelled, then report "duplicate" as though nothing had happened.
    if _is_stale(user, occurred_at):
        logger.info("billing: dropping superseded checkout event for %s", user.id)
        recorded = await _record_event(user, event_id, event_type)
        # The plan was still paid for: a newer subscription event moves the tier, but it grants no credits (#704).
        await _grant_plan_credits(event_id, user, session)
        return "stale" if recorded else "duplicate"

    user.stripe_subscription_id = session.get("subscription") or user.stripe_subscription_id
    user.subscription_tier = _checkout_plan(session)
    user.subscription_status = "active"
    user.subscription_cancel_at_period_end = False
    changed: dict[str, Any] = {
        "stripe_subscription_id": user.stripe_subscription_id,
        "subscription_tier": user.subscription_tier,
        "subscription_status": user.subscription_status,
        "subscription_cancel_at_period_end": user.subscription_cancel_at_period_end,
    }
    if occurred_at:
        user.subscription_synced_at = occurred_at
        changed["subscription_synced_at"] = occurred_at
    await _persist_user_fields(user, **changed)

    recorded = await _record_event(user, event_id, event_type)
    # Still attempted on a redelivery: a crash after recording must not cost the subscriber their credits.
    await _grant_plan_credits(event_id, user, session)
    return "subscribed" if recorded else "duplicate"


async def _grant_plan_credits(event_id: str, user: User, session: dict[str, Any]) -> None:
    """Grant the monthly allocation of the plan this checkout paid for, once per event (#704)."""
    plan = _checkout_plan(session)
    await _grant_once(event_id, lambda: credits_service.grant_plan_allocation(user.id, plan))


def _unknown_price_tier(user: User, subscription: dict[str, Any], price_tiers: dict[str, str] | None) -> str:
    """What a paid subscription on a Price not configured here is worth: the plan the user already has.

    A rotated or unset Price id must not quietly move an Enterprise subscriber to Pro (or the reverse) while they
    keep paying; it is logged so the configuration gets fixed.
    """
    if price_tiers and subscription_plan(subscription, price_tiers) is None:
        logger.warning("billing: subscription %s is on a Price not configured here", subscription.get("id"))
    return user.subscription_tier if tiers.is_paid(user.subscription_tier) else tiers.PRO


def _checkout_plan(session: dict[str, Any]) -> str:
    """The plan a subscription checkout was for (#695); Pro for a session created before #695."""
    plan = (session.get("metadata") or {}).get(PLAN_METADATA_KEY)
    return plan if tiers.is_paid(plan) else tiers.PRO


async def _grant_once(event_id: str, grant: Callable[[], Awaitable[object]]) -> bool:
    """Run ``grant`` for this recorded event at most once across redeliveries; False if another delivery has it.

    Recording and marking are two writes in two collections, so "look, then grant" is only safe sequentially: a
    redelivery landing mid-grant would read ``credits_granted_at`` as None and grant again (PR #421). The conditional
    update is the claim, and a failed grant releases it so a redelivery can retry.
    """
    collection = BillingEvent.get_pymongo_collection()
    claimed = await collection.find_one_and_update(
        {"stripe_event_id": event_id, "credits_granted_at": None},
        {"$set": {"credits_granted_at": datetime.now(timezone.utc)}},
    )
    if claimed is None:
        return False
    try:
        await grant()
    except Exception:
        try:
            await collection.update_one({"stripe_event_id": event_id}, {"$set": {"credits_granted_at": None}})
        except Exception:  # the grant's own error is the one to surface; this only costs the redelivery its retry
            logger.exception("billing: could not release the grant claim on %s", event_id)
        raise
    return True


async def _handle_topup(
    event_id: str, event_type: str, user: User, pack_id: str, payment_intent: str | None = None
) -> str:
    """Credit a paid top-up pack (US-26.4 AC1).

    Ordering mirrors the subscription handlers: the grant lands **before** the ledger row,
    so a crash between the two cannot lose a musician credits they paid for. Unlike a
    tier flip, a grant is *not* naturally idempotent — crediting twice is a real gift — so
    the ledger insert is what makes it once-only, and a redelivery that finds the row
    already present must not grant again.

    That is why the order is inverted here relative to the subscription path: correctness
    demands the record decide, so the record is written first and the grant only follows
    if it was genuinely new.
    """
    pack = CREDIT_PACKS.get(pack_id)
    if pack is None:
        logger.warning("billing: paid checkout names unknown pack %r for %s", pack_id, user.id)
        await _record_event(user, event_id, event_type)
        return "unknown_pack"

    await _record_event(user, event_id, event_type)

    # With its PaymentIntent the pack is granted through its own record on the user, which a refund (even one that
    # came first) reads in the same atomic update. A session without one (none are made that way) grants as before.
    if payment_intent:
        grant = lambda: credits_service.grant_topup(user.id, payment_intent, pack["credits"])  # noqa: E731
    else:
        grant = lambda: credits_service.grant_purchased_credits(user.id, pack["credits"])  # noqa: E731
    if not await _grant_once(event_id, grant):
        return "duplicate"

    logger.info("billing: granted %s credits to %s (pack %s)", pack["credits"], user.id, pack_id)
    return "topped_up"


async def _handle_charge_refunded(event_id: str, event_type: str, charge: dict[str, Any]) -> str:
    """Take back a refunded pack's share of its credits, once, never below zero.

    ``charge.refunded`` is sent for full and partial refunds, and its charge carries ``amount_refunded``, the total
    refunded so far. All the credit bookkeeping is one atomic update of the user's record for that PaymentIntent (see
    ``credits_service.refund_topup``), so redeliveries, late or overlapping partial refunds and a refund that beats
    its checkout event all settle to the same balance. A charge that is not a pack (a subscription) leaves a record
    that no grant ever reads.
    """
    payment_intent = charge.get("payment_intent")
    amount, refunded = charge.get("amount"), charge.get("amount_refunded")
    if (
        not isinstance(payment_intent, str)
        or not payment_intent.replace("_", "").isalnum()
        or not isinstance(amount, int)
        or amount <= 0
        or not isinstance(refunded, int)
        or refunded < 0
    ):
        logger.warning("billing: refund event %s has no PaymentIntent or usable amounts", event_id)
        return "ignored"
    user = await _user_for_customer(charge.get("customer"))
    if user is None:
        logger.warning("billing: refund for unknown customer %r", charge.get("customer"))
        return "unknown_customer"

    # One history row per refunded charge, showing the total refunded so far: an upsert that only raises the amount,
    # so overlapping, late and retried deliveries all leave the same row. Written for any refund of a known customer's
    # charge, subscription charges included; only a pack's credits are changed, below, and never the plan.
    total = min(refunded, amount)
    await BillingEvent.get_pymongo_collection().update_one(
        {"stripe_event_id": f"refund_{payment_intent}"},
        {
            "$max": {"amount_cents": total},
            # Dated at the first refund, so a retried or late delivery can't move it in the history.
            "$setOnInsert": {
                "created_at": datetime.now(timezone.utc),
                "user_id": user.id,
                "event_type": event_type,
                "currency": charge.get("currency"),
                "status": "refunded",
                "description": "Refunded",
                "credits_granted_at": None,
            },
        },
        upsert=True,
    )

    applied = await credits_service.refund_topup(user.id, payment_intent, refunded, amount)
    if applied is None:
        return "unknown_customer"
    newly_refunded, taken = applied
    if newly_refunded == 0:
        # Every real refund raises the total, so this is a redelivery or an older partial refund arriving late.
        return "duplicate"
    logger.info("billing: refund of %s (%s cents) took back %s credits from %s", payment_intent, total, taken, user.id)
    return "refunded"


async def _handle_subscription_change(
    event_id: str,
    event_type: str,
    subscription: dict[str, Any],
    occurred_at: datetime | None = None,
    price_tiers: dict[str, str] | None = None,
) -> str:
    """Mirror a subscription's current state, including its end (AC2) and downgrade.

    **Stripe does not guarantee event ordering.** A redelivery or a slow first delivery
    can land an *older* snapshot after a newer one, and since each carries its own event
    id the idempotency guard does not catch it — so a stale ``incomplete`` or
    ``past_due`` snapshot could overwrite a subscription that is now active and
    downgrade a paying musician. The guard below drops anything older than the last
    snapshot applied.

    Raised in review on PR #420, where the concrete case was
    ``customer.subscription.created`` (status ``incomplete`` while a 3DS card is
    confirming) arriving after Pro had already been granted. That event type is no
    longer handled at all — ``checkout.session.completed`` grants access and
    ``updated``/``deleted`` carry every subsequent transition — but the ordering problem
    is general, so it is fixed generally rather than by removing the one messenger.
    """
    user = await _user_for_customer(subscription.get("customer"))
    if user is None:
        logger.warning("billing: subscription event for unknown customer %r", subscription.get("customer"))
        return "unknown_customer"

    if _is_stale(user, occurred_at):
        logger.info(
            "billing: dropping out-of-order %s (%s older than last sync %s)",
            event_type,
            occurred_at,
            user.subscription_synced_at,
        )
        return "stale"

    fields = subscription_fields(subscription, price_tiers, _unknown_price_tier(user, subscription, price_tiers))
    if occurred_at:
        fields["subscription_synced_at"] = occurred_at
    if event_type == "customer.subscription.deleted":
        # Deletion is terminal whatever the payload's status says — the subscription is
        # gone, so the entitlement is too.
        fields["subscription_tier"] = tiers.FREE
        fields["subscription_status"] = "canceled"

    for key, value in fields.items():
        setattr(user, key, value)
    await _persist_user_fields(user, **fields)

    if not await _record_event(user, event_id, event_type):
        return "duplicate"
    return fields["subscription_tier"]


async def _handle_invoice(
    event_id: str,
    event_type: str,
    invoice: dict[str, Any],
    occurred_at: datetime | None = None,
) -> str:
    """Record a charge (AC4); mark the grace period on failure (AC3).

    A failure does **not** touch the tier. Stripe drives the downgrade through the
    subscription's own lifecycle once its retries are exhausted, and that is the only
    place the entitlement should move.
    """
    user = await _user_for_customer(invoice.get("customer"))
    if user is None:
        logger.warning("billing: invoice for unknown customer %r", invoice.get("customer"))
        return "unknown_customer"

    # Identity check, not just a tier check. Raised in review on PR #420: a customer who
    # cancels and later resubscribes keeps the same Stripe customer but gets a NEW
    # subscription id, so a delayed invoice event for the dead one would otherwise be
    # applied to the live one — a false "we couldn't take your last payment" on a
    # subscription that was never charged, or worse, a late ``invoice.paid`` clearing a
    # *genuine* past_due and telling the musician a real problem is resolved.
    #
    # The ``subscription_synced_at`` watermark closes this for subscription events;
    # invoices carry their own identity, so they get compared rather than timestamped.
    # An invoice with no ``subscription`` is a one-off charge (credit top-ups, US-26.4)
    # and is not about the subscription at all, so it passes through.
    invoice_subscription = invoice_subscription_id(invoice)

    # A one-off charge says nothing about the subscription. Credit top-ups (US-26.4, the
    # next issue) are exactly this, and without the guard a paid top-up would clear a
    # real ``past_due`` — telling a musician their failing card is fine — while a failed
    # top-up would open a false one on a perfectly healthy subscription. Recorded either
    # way: it is still a charge, and billing history is about charges.
    # Raised in review on PR #420, before US-26.4 could walk into it. Checked before the ordering guard: a one-off
    # touches no subscription state, so its order against subscription invoices doesn't matter, and it keeps its label.
    if not invoice_subscription:
        if not await _record_event(
            user, event_id, event_type, invoice=invoice, description=_one_off_description(invoice)
        ):
            return "duplicate"
        return "one_off"

    # Ordering guard, mirroring the subscription one. The correlation check below catches
    # a *different* subscription; this catches reordering **within** the current one — an
    # out-of-order ``payment_failed`` landing after a newer ``invoice.paid`` would
    # otherwise leave "we couldn't take your last payment" on an account that is current.
    # Raised in review on PR #420. The tier is unaffected either way (only subscription
    # events move the entitlement), so this is a misleading banner rather than a money
    # bug — but a banner telling someone to fix a card that is fine is still wrong.
    if _is_stale_invoice(user, occurred_at):
        logger.info("billing: dropping out-of-order %s for %s", event_type, user.id)
        if not await _record_event(user, event_id, event_type, invoice=invoice):
            return "duplicate"
        return "stale"

    if invoice_subscription and user.stripe_subscription_id and invoice_subscription != user.stripe_subscription_id:
        logger.info(
            "billing: invoice for superseded subscription %s (current %s) — recorded, not applied",
            invoice_subscription,
            user.stripe_subscription_id,
        )
        if not await _record_event(user, event_id, event_type, invoice=invoice):
            return "duplicate"
        return "superseded"

    if event_type == "invoice.payment_failed":
        # Only meaningful for someone who currently *has* the entitlement. A late failure
        # for a subscription that already ended must not resurrect a paid-looking status
        # on a free account — that is the state that used to lock them out of
        # resubscribing (see the guard in create_checkout_session).
        if not tiers.is_paid(user.subscription_tier):
            logger.info("billing: ignoring payment failure for a non-subscriber %s", user.id)
            if not await _record_event(user, event_id, event_type, invoice=invoice):
                return "duplicate"
            return "not_subscribed"

        user.subscription_status = "past_due"
        past_due: dict[str, Any] = {"subscription_status": "past_due"}
        if occurred_at:
            user.invoice_synced_at = occurred_at
            past_due["invoice_synced_at"] = occurred_at
        await _persist_user_fields(user, **past_due)
        if not await _record_event(user, event_id, event_type, invoice=invoice):
            return "duplicate"
        return "past_due"

    # The paid period is the one a checkout started, and no subscription event carries it then (#705). $max, so an
    # invoice for an earlier period never moves the renewal date back.
    paid_until = _timestamp(_invoice_period_end(invoice))
    # Not for a subscription that has since ended; an invoice may still land before its checkout links one.
    if paid_until and (tiers.is_paid(user.subscription_tier) or not user.stripe_subscription_id):
        await User.get_pymongo_collection().update_one(
            {"_id": user.id}, {"$max": {"subscription_current_period_end": paid_until}}
        )

    # A successful charge clears a grace period that a previous failure set.
    if user.subscription_status == "past_due":
        user.subscription_status = "active"
        cleared: dict[str, Any] = {"subscription_status": "active"}
        if occurred_at:
            user.invoice_synced_at = occurred_at
            cleared["invoice_synced_at"] = occurred_at
        await _persist_user_fields(user, **cleared)
    elif occurred_at:
        # Nothing to change, but the watermark still advances so a later-arriving older
        # failure cannot re-open a grace period this payment already settled.
        user.invoice_synced_at = occurred_at
        await _persist_user_fields(user, invoice_synced_at=occurred_at)

    if not await _record_event(user, event_id, event_type, invoice=invoice):
        return "duplicate"
    return "paid"
