"""Who gets the free monthly credits: one account per address, a few new accounts per network a day.

Off unless ``ACEMUSIC_API_FREE_CREDIT_RULES_ENABLED`` is on. While on:

* Email sign-in refuses throwaway domains (``data/disposable_email_domains.txt``) and their subdomains.
* A new account starts without the free monthly credits, and isn't topped up to them each
  month, when its address read canonically (:func:`canonical_email`) already has an account,
  or when its network has already opened :data:`NEW_ACCOUNTS_PER_IP_PER_DAY` new accounts
  that UTC day. It can still sign in, and buy credits or a plan while sales are open; :func:`notice` says why it has none.

Signing in to an existing account is never affected. Every new account stores its canonical
address whether or not the rules are on, so turning them on later also sees accounts opened before.

The per-network count is stored (``models.signup_network_count``) under a keyed hash of the network and
the day, so it survives a deploy and every API worker shares it; the address itself is never stored.

shortcut: two sign-ups racing on one canonical address can both get the credits.
"""

from __future__ import annotations

import hashlib
import hmac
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

#: Why a new account was opened without the free credits (stored on ``User.free_credits_withheld``).
ADDRESS_HAS_ACCOUNT = "address_has_account"
NETWORK_LIMIT = "network_limit"

_NOTICES = {
    ADDRESS_HAS_ACCOUNT: "Free credits go to one account per email address, and this address already has one.",
    NETWORK_LIMIT: (
        f"Free credits go to at most {NEW_ACCOUNTS_PER_IP_PER_DAY} new accounts per network each day, "
        "and this account was opened after that."
    ),
}
#: Added only while credits and plans are on sale (:func:`sales_open`).
_CAN_BUY = " You can still buy credits or a plan."

_GMAIL_DOMAINS = {"gmail.com", "googlemail.com"}
_DOMAIN_LIST = Path(__file__).resolve().parent.parent / "data" / "disposable_email_domains.txt"


def canonical_email(email: str) -> str:
    """The form two addresses share when they reach the same inbox.

    Lower case, with a ``+tag`` removed; for Gmail, dots removed and googlemail.com read as
    gmail.com. Only used to tell whether an address already has an account: the account
    keeps, and signs in with, the address as it was given.
    """
    email = email.strip().lower()
    local, at, domain = email.rpartition("@")
    if not at or not local:
        return email
    local = local.split("+", 1)[0]
    if domain in _GMAIL_DOMAINS:
        local, domain = local.replace(".", ""), "gmail.com"
    return f"{local}@{domain}" if local else email


@cache
def _throwaway_domains() -> frozenset[str]:
    lines = _DOMAIN_LIST.read_text(encoding="utf-8").splitlines()
    return frozenset(line.strip() for line in lines if line.strip() and not line.startswith("#"))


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


@dataclass(frozen=True, repr=False)
class SignupRules:
    """What a sign-in that may open an account needs to apply the rules."""

    #: The client's IP, or None when it can't be told apart from the proxy's (the network rule is then skipped).
    ip_key: str | None
    #: The server secret the network key is made with (``ACEMUSIC_API_JWT_SECRET_KEY``).
    secret: str

    def __repr__(self) -> str:  # never show the secret or the address in a log or traceback
        return f"SignupRules(network_rule={'on' if self.ip_key else 'skipped'})"


def network_key(ip: str, day: str, secret: str) -> str:
    """The keyed hash a network's count for ``day`` (YYYY-MM-DD, UTC) is stored under."""
    if not secret:
        raise RuntimeError("ACEMUSIC_API_JWT_SECRET_KEY is not set; cannot key the per-network count.")
    message = _NETWORK_HMAC_DOMAIN + ip.encode("utf-8") + b"\x00" + day.encode("ascii")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


async def count_new_account(ip: str, secret: str, now: datetime | None = None) -> int:
    """Count one new account for ``ip`` today (UTC), atomically, and return that day's count including it."""
    now = now or datetime.now(timezone.utc)
    day_start = now.astimezone(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    doc = await SignupNetworkCount.get_pymongo_collection().find_one_and_update(
        {"key": network_key(ip, day_start.strftime("%Y-%m-%d"), secret)},
        {"$inc": {"count": 1}, "$setOnInsert": {"expire_at": day_start + timedelta(days=1) + _EXPIRY_GRACE}},
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    return int(doc["count"])


async def release_network_slot(rules: SignupRules | None) -> None:
    """Give back the slot :func:`withheld_reason` counted when the account it was for wasn't saved.

    A concurrent first sign-in can win the insert, and the loser then returns that account: without this,
    one account would use two of its network's slots. Never raises, so it can't hide the insert's own error;
    a failure here only leaves the count one too high for the rest of the day.
    """
    if rules is None or rules.ip_key is None:
        return
    now = datetime.now(timezone.utc)
    try:
        await SignupNetworkCount.get_pymongo_collection().update_one(
            {"key": network_key(rules.ip_key, now.strftime("%Y-%m-%d"), rules.secret), "count": {"$gt": 0}},
            {"$inc": {"count": -1}},
        )
    except Exception:  # noqa: BLE001 - see the docstring
        logger.warning("Free-credit rules: could not give back a network slot after an account wasn't saved")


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
    return SignupRules(ip_key=key, secret=settings.jwt_secret_key)


async def withheld_reason(canonical: str, rules: SignupRules | None) -> str | None:
    """Why the account about to be opened for ``canonical`` gets no free credits, or None if it gets them."""
    if rules is None:
        return None
    # Every new account counts against its network, including one refused for its address.
    within_network_limit = (
        rules.ip_key is None or await count_new_account(rules.ip_key, rules.secret) <= NEW_ACCOUNTS_PER_IP_PER_DAY
    )
    # Accounts opened before canonical addresses were stored match on their address, when it is already canonical.
    existing = await User.find_one({"$or": [{"canonical_email": canonical}, {"email": canonical}]})
    if existing is not None:
        return ADDRESS_HAS_ACCOUNT
    if not within_network_limit:
        return NETWORK_LIMIT
    return None


async def new_account_fields(email: str, rules: SignupRules | None) -> dict[str, object]:
    """The fields a new account for ``email`` starts with under the rules."""
    canonical = canonical_email(email)
    reason = await withheld_reason(canonical, rules)
    from . import credits  # the balance is written only in credits.py

    fields: dict[str, object] = {"canonical_email": canonical, **credits.new_account_balance(reason)}
    if reason is not None:
        fields["free_credits_withheld"] = reason
    return fields


def gets_free_allocation(user: User) -> bool:
    """False for a free-plan account opened without the free credits; a paid plan always gets its allocation."""
    return not (user.free_credits_withheld and tiers.normalise(user.subscription_tier) == tiers.FREE)


def sales_open(settings: ApiSettings) -> bool:
    """Whether credits and plans can be bought now: billing is set up and sales aren't paused."""
    return settings.stripe_enabled and not settings.sales_paused


def notice(user: User, settings: ApiSettings) -> str | None:
    """A plain explanation for an account that doesn't get the free credits, or None.

    It says the account can still buy credits or a plan only while that is true (:func:`sales_open`).
    """
    if gets_free_allocation(user):
        return None
    reason = _NOTICES.get(user.free_credits_withheld or "")
    if reason is None:
        return None
    return reason + _CAN_BUY if sales_open(settings) else reason
