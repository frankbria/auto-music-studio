"""Who gets the free monthly credits: one account per address, a few new accounts per network a day, one per browser a month.

Off unless ``ACEMUSIC_API_FREE_CREDIT_RULES_ENABLED`` is on. While on:

* Every sign-in path (email, Google, Discord) refuses a new account on a throwaway domain
  (``data/disposable_email_domains.txt``) or its subdomains.
* A new account starts without the free monthly credits, and isn't topped up to them each
  month, when its address read canonically (:func:`canonical_email`) already has an account,
  when its network (an IPv4 address, or an IPv6 /64) has already opened :data:`NEW_ACCOUNTS_PER_IP_PER_DAY`
  new accounts that UTC day, when the address is on an email relay service (:data:`RELAY_DOMAINS`), or when it is
  opened in a browser that opened an account with the free credits in the last 30 days (:data:`BROWSER_COOKIE`).
  It can still sign in, and buy credits or a plan while sales are open; :func:`notice` says why it has none.

Signing in to an existing account is never affected. Every new account stores its canonical
address whether or not the rules are on, so turning them on later also sees accounts opened before.

The per-network count is stored (``models.signup_network_count``) under a keyed hash of the network and
the day, so it survives a deploy and every API worker shares it; the address itself is never stored.

shortcut: two sign-ups racing on one canonical address can both get the credits. An insert that fails
for any reason other than losing the unique-index race keeps its network slot, since the database may
have saved the account even though the client saw an error; that errs towards withholding the credits.
Likewise, while two first sign-ins for one address race, both hold a slot until the loser gives its back,
so a third account from that network opened in that instant can be refused its credits. Fixing that would
mean counting after the insert and revisiting the decision; the case is narrow and errs the same way.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from functools import cache
from pathlib import Path

from fastapi import Request
from pymongo import ReturnDocument

from ..models.signup_network_count import SignupNetworkCount
from ..models.user import User
from ..settings import ApiSettings
from ..utils.rate_limit import _is_trusted, client_key
from . import tiers

logger = logging.getLogger(__name__)

NEW_ACCOUNTS_PER_IP_PER_DAY = 3
#: A free-plan account is topped up each month only if it made a billed request this recently.
ACTIVE_WINDOW = timedelta(days=60)

#: Why a new account was opened without the free credits (stored on ``User.free_credits_withheld``).
ADDRESS_HAS_ACCOUNT = "address_has_account"
NETWORK_LIMIT = "network_limit"
#: Opened on an email relay address (SimpleLogin, Firefox Relay and the like), which gives unlimited addresses.
RELAY_ADDRESS = "relay_address"
BROWSER_LIMIT = "browser_limit"

#: A first-party cookie, set by the web app after a sign-in to an account that got the free credits in the last
#: :data:`BROWSER_WINDOW`, that marks the browser for the rest of that window. A new account opened in a marked
#: browser gets no free credits. The browser's copy holds only when it runs out (so a later sign-in never shortens
#: it); the web app forwards it here as ``=1`` while it runs, and it is used for nothing else.
BROWSER_COOKIE = "ams_free_claimed"
BROWSER_WINDOW = timedelta(days=30)

_NOTICES = {
    ADDRESS_HAS_ACCOUNT: "Free credits go to one account per email address, and this address already has one.",
    NETWORK_LIMIT: (
        f"Free credits go to at most {NEW_ACCOUNTS_PER_IP_PER_DAY} new accounts per network each day, "
        "and this account was opened after that."
    ),
    RELAY_ADDRESS: "Free credits don't go to accounts on email relay addresses.",
    BROWSER_LIMIT: "Free credits go to one new account per browser every 30 days, and this browser already opened one.",
}
_PENDING_NOTICE = "Your free credits arrive when you first create something."
DEFERRED_NOTICE = "Free credits for new accounts ran out for today. Yours arrive tomorrow, with the first thing you create after midnight UTC."

#: Added only while credits and plans are on sale (:func:`sales_open`).
_CAN_BUY = " You can still buy credits or a plan."

_GMAIL_DOMAINS = {"gmail.com", "googlemail.com"}
#: Yahoo's disposable addresses are ``base-keyword@``; a Yahoo username itself can't contain a hyphen.
_YAHOO_DOMAINS = {"yahoo.com", "ymail.com", "rocketmail.com"}
_DOMAIN_LIST = Path(__file__).resolve().parent.parent / "data" / "disposable_email_domains.txt"


def canonical_email(email: str) -> str:
    """The form two addresses share when they reach the same inbox.

    Lower case, with a ``+tag`` removed; for Yahoo, a ``-keyword`` removed; for Gmail, dots removed and
    googlemail.com read as gmail.com. Only used to tell whether an address already has an account: the account
    keeps, and signs in with, the address as it was given.
    """
    email = email.strip().lower()
    local, at, domain = email.rpartition("@")
    if not at or not local:
        return email
    local = local.split("+", 1)[0]
    if domain in _YAHOO_DOMAINS or domain.startswith("yahoo."):
        local = local.split("-", 1)[0]
    if domain in _GMAIL_DOMAINS:
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}" if local else email


@cache
def _throwaway_domains() -> frozenset[str]:
    lines = _DOMAIN_LIST.read_text(encoding="utf-8").splitlines()
    return frozenset(line.strip() for line in lines if line.strip() and not line.startswith("#"))


#: Email relay services: each gives its user unlimited addresses that all reach one inbox. Such an address can sign up
#: and buy, but gets no free credits.
RELAY_DOMAINS = frozenset(
    {
        "simplelogin.com",
        "simplelogin.co",
        "simplelogin.fr",
        "aleeas.com",
        "slmails.com",
        "slmail.me",
        "silomails.com",
        "passinbox.com",
        "passmail.net",
        "passmail.com",
        "passfwd.com",
        "mozmail.com",
        "duck.com",
        "anonaddy.com",
        "anonaddy.me",
        "addy.io",
        "33mail.com",
        "privaterelay.appleid.com",
    }
)


def _under(domain: str, listed: frozenset[str]) -> bool:
    parts = domain.split(".")
    return any(".".join(parts[i:]) in listed for i in range(len(parts) - 1))


def is_relay(email: str) -> bool:
    """True when the address's domain, or a domain it is under, is an email relay service."""
    return _under(email.strip().lower().rpartition("@")[2], RELAY_DOMAINS)


def is_throwaway(email: str) -> bool:
    """True when the address's domain, or a domain it is under, is on the throwaway list."""
    domain = email.strip().lower().rpartition("@")[2]
    parts = domain.split(".")
    listed = _throwaway_domains()
    return any(".".join(parts[i:]) in listed for i in range(len(parts) - 1))


#: Keeps these keys apart from every other HMAC made with the same secret (the sign-in codes use their own label).
_NETWORK_HMAC_DOMAIN = b"acemusic-signup-network\x00"

#: How long after the UTC day ends its documents stay before the TTL index deletes them.
_EXPIRY_GRACE = timedelta(hours=1)


@dataclass(frozen=True)
class NetworkSlot:
    """Where one sign-in's network is counted: the day's keyed hash, and when that day's document expires."""

    key: str
    expire_at: datetime


@dataclass(frozen=True)
class SignupRules:
    """What a sign-in that may open an account needs to apply the rules."""

    #: The network's slot for the day of this request, or None when the network rule is skipped (the client's IP
    #: can't be told apart from the proxy's, or no server secret is set). The IP itself goes no further.
    slot: NetworkSlot | None
    #: The browser carries :data:`BROWSER_COOKIE`: an account with the free credits was opened in it lately.
    browser_claimed: bool = False


def network_key(ip: str, day: str, secret: str) -> str:
    """The keyed hash a network's count for ``day`` (YYYY-MM-DD, UTC) is stored under."""
    if not secret:
        raise RuntimeError("ACEMUSIC_API_JWT_SECRET_KEY is not set; cannot key the per-network count.")
    message = _NETWORK_HMAC_DOMAIN + ip.encode("utf-8") + b"\x00" + day.encode("ascii")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def network_of(ip: str) -> str:
    """What counts as one network: an IPv4 address, or an IPv6 address's /64 (one home or server usually has a whole
    /64, so counting single IPv6 addresses would let one network open unlimited accounts)."""
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if isinstance(address, ipaddress.IPv6Address):
        return str(ipaddress.IPv6Network(f"{address}/64", strict=False))
    return ip


def network_slot(ip: str, secret: str, now: datetime | None = None) -> NetworkSlot:
    """The slot ``ip`` is counted in on the UTC day of ``now``; worked out once per request, so a sign-in that
    runs past midnight counts and gives back the same day's slot."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return NetworkSlot(
        key=network_key(network_of(ip), day_start.strftime("%Y-%m-%d"), secret),
        expire_at=day_start + timedelta(days=1) + _EXPIRY_GRACE,
    )


async def count_new_account(slot: NetworkSlot) -> int:
    """Count one new account in ``slot``, atomically, and return that day's count including it."""
    doc = await SignupNetworkCount.get_pymongo_collection().find_one_and_update(
        {"key": slot.key},
        {"$inc": {"count": 1}, "$setOnInsert": {"expire_at": slot.expire_at}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int(doc["count"])


async def release_network_slot(rules: SignupRules | None) -> None:
    """Give back the count :func:`withheld_reason` added, when the insert proved no account was opened for it.

    Called only when the insert lost the unique-index race to a concurrent first sign-in, which then supplies
    the account: without this, one account would use two of its network's slots. Never raises, so it can't
    hide the caller's own outcome; a failure here only leaves the count one too high for the rest of the day.
    """
    if rules is None or rules.slot is None:
        return
    try:
        await SignupNetworkCount.get_pymongo_collection().update_one(
            {"key": rules.slot.key, "count": {"$gt": 0}}, {"$inc": {"count": -1}}
        )
    except Exception:  # noqa: BLE001 - see the docstring
        logger.warning("Free-credit rules: could not give back a network slot after a lost sign-up race")


_daily_cap = 0


def configure(settings: ApiSettings) -> None:
    """Read the site-wide daily ceiling on free grants (``ACEMUSIC_API_FREE_CREDIT_DAILY_CAP``) at app start."""
    global _daily_cap
    _daily_cap = settings.free_credit_daily_cap


def _grants_slot(now: datetime) -> NetworkSlot:
    """The day's site-wide count of free grants. Keyed by the date alone: it holds nothing about anyone."""
    day_start = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    return NetworkSlot(key=f"free-grants:{day_start:%Y-%m-%d}", expire_at=day_start + timedelta(days=1) + _EXPIRY_GRACE)


async def take_daily_grant(now: datetime | None = None) -> NetworkSlot | None:
    """Count one free grant against today's ceiling. The slot it used, or None when the ceiling is reached.

    With the ceiling off, nothing is counted and a slot-less grant is allowed (returns a slot that isn't stored).
    """
    now = now or datetime.now(timezone.utc)
    slot = _grants_slot(now)
    if _daily_cap <= 0:
        return slot
    if await count_new_account(slot) > _daily_cap:
        await _give_back(slot)
        return None
    return slot


async def give_back_daily_grant(slot: NetworkSlot) -> None:
    """Return a grant slot that ended up unused (another request granted the credits first)."""
    if _daily_cap > 0:
        await _give_back(slot)


async def _give_back(slot: NetworkSlot) -> None:
    try:
        await SignupNetworkCount.get_pymongo_collection().update_one(
            {"key": slot.key, "count": {"$gt": 0}}, {"$inc": {"count": -1}}
        )
    except Exception:  # noqa: BLE001 - a count left one too high only tightens the day's ceiling
        logger.warning("Free-credit rules: could not give back a daily grant slot")


async def recently_active(user: User, now: datetime) -> bool:
    """Whether ``user`` made a billed request within :data:`ACTIVE_WINDOW`.

    Accounts from before ``last_active_at`` was kept are judged by their newest job.
    """
    since = now - ACTIVE_WINDOW
    last = user.last_active_at
    if last is None:
        from ..models.job import Job

        newest = await Job.find(Job.user_id == user.id).sort("-created_at").limit(1).to_list()
        last = newest[0].created_at if newest else None
    if last is None:
        return False
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return last >= since


def rules_for(request: Request, settings: ApiSettings) -> SignupRules | None:
    """The rules for this request, or None while they are off."""
    if not settings.free_credit_rules_enabled:
        return None
    key: str | None = client_key(request, settings.trusted_proxy_set)
    if not settings.trusted_proxy_set:
        # Sign-ins reach the API through the web app's proxy, so with no trusted proxy configured every
        # sign-up would share the proxy's one count, and after three a day nobody would get the free
        # credits. Skip that rule, loudly, until ACEMUSIC_API_TRUSTED_PROXIES is set.
        logger.warning(
            "Free-credit rules: ACEMUSIC_API_TRUSTED_PROXIES is not set, so the per-network limit is skipped"
        )
        key = None
    elif _is_trusted(key, settings.trusted_proxy_set):
        # The proxy didn't forward the visitor's IP: the same shared count. Skip that rule, loudly.
        logger.warning("Free-credit rules: no client IP was forwarded, so the per-network limit is skipped")
        key = None
    elif not settings.jwt_secret_key:
        # The network count is keyed with the server secret; without one there is nothing safe to store.
        logger.warning("Free-credit rules: ACEMUSIC_API_JWT_SECRET_KEY is not set, so the per-network limit is skipped")
        key = None
    return SignupRules(
        slot=network_slot(key, settings.jwt_secret_key) if key else None,
        browser_claimed=request.cookies.get(BROWSER_COOKIE) == "1",
    )


async def withheld_reason(canonical: str, rules: SignupRules | None) -> str | None:
    """Why the account about to be opened for ``canonical`` gets no free credits, or None if it gets them."""
    if rules is None:
        return None
    # Look the address up before counting, so a failed lookup can't use up a slot.
    # Accounts opened before canonical addresses were stored match on their address, when it is already canonical.
    existing = await User.find_one({"$or": [{"canonical_email": canonical}, {"email": canonical}]})
    # Every new account counts against its network, including one refused for its address.
    within_network_limit = rules.slot is None or await count_new_account(rules.slot) <= NEW_ACCOUNTS_PER_IP_PER_DAY
    if existing is not None:
        return ADDRESS_HAS_ACCOUNT
    if not within_network_limit:
        return NETWORK_LIMIT
    if is_relay(canonical):
        return RELAY_ADDRESS
    if rules.browser_claimed:
        return BROWSER_LIMIT
    return None


async def new_account_fields(email: str, rules: SignupRules | None) -> dict[str, object]:
    """The fields a new account for ``email`` starts with under the rules."""
    canonical = canonical_email(email)
    reason = await withheld_reason(canonical, rules)
    from . import credits  # the balance is written only in credits.py

    # Under the rules even an account that qualifies starts empty: its free credits come with its first billed creation.
    pending = rules is not None and reason is None
    fields: dict[str, object] = {"canonical_email": canonical, **credits.new_account_balance(reason, pending=pending)}
    if reason is not None:
        fields["free_credits_withheld"] = reason
    if pending:
        fields["free_credits_pending"] = True
    return fields


def gets_free_allocation(user: User) -> bool:
    """False for a free-plan account opened without the free credits; a paid plan always gets its allocation."""
    return not (user.free_credits_withheld and tiers.normalise(user.subscription_tier) == tiers.FREE)


def browser_mark_seconds(user: User, settings: ApiSettings, now: datetime | None = None) -> int | None:
    """How long the browser that just signed in to ``user`` should carry :data:`BROWSER_COOKIE`, or None.

    Marked while the rules are on, for a free-plan account that got the free credits, until
    :data:`BROWSER_WINDOW` after it was opened.
    """
    if not settings.free_credit_rules_enabled or user.free_credits_withheld:
        return None
    if tiers.normalise(user.subscription_tier) != tiers.FREE:
        return None
    now = now or datetime.now(timezone.utc)
    created = user.created_at if user.created_at.tzinfo else user.created_at.replace(tzinfo=timezone.utc)
    remaining = int((created + BROWSER_WINDOW - now).total_seconds())
    return remaining if remaining > 0 else None


def sales_open(settings: ApiSettings) -> bool:
    """Whether credits and plans can be bought now: billing is set up and sales aren't paused."""
    return settings.stripe_enabled and not settings.sales_paused


def notice(user: User, settings: ApiSettings) -> str | None:
    """A plain explanation for an account that doesn't get the free credits, or None.

    It says the account can still buy credits or a plan only while that is true (:func:`sales_open`).
    """
    if user.free_credits_pending and tiers.normalise(user.subscription_tier) == tiers.FREE:
        deferred = user.free_credits_deferred_at
        if deferred is not None:
            deferred = deferred if deferred.tzinfo else deferred.replace(tzinfo=timezone.utc)
            if deferred.date() == datetime.now(timezone.utc).date():
                return DEFERRED_NOTICE
        return _PENDING_NOTICE
    if gets_free_allocation(user):
        return None
    reason = _NOTICES.get(user.free_credits_withheld or "")
    if reason is None:
        return None
    return reason + _CAN_BUY if sales_open(settings) else reason
