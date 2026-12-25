"""Email sign-in by one-time code.

The flow is two calls, both under ``/api/v1/auth/email``:

* ``start``: send a 6-digit code to an address and set a per-browser cookie;
* ``verify``: check the code, in the browser that holds that cookie, and sign in.

This module holds the pieces that don't touch HTTP routing: address normalisation, the
code and its keyed hash, the database-backed sending limits, and the Resend client.
``send_code_email`` is referenced through this module (not imported by name) so route
tests can stand in for the outside email service, as they do for the OAuth providers.

Nothing here stores or sends anything unless :attr:`ApiSettings.email_signin_enabled`;
the router checks that first.
"""

import hashlib
import hmac
import logging
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import httpx

from ..models import SigninCode
from ..services import users as user_service
from ..settings import ApiSettings

logger = logging.getLogger(__name__)

#: How long a code can be used, and how long its record (and so the sending history) is kept.
CODE_TTL = timedelta(minutes=10)
RECORD_TTL = timedelta(hours=24)
CODE_DIGITS = 6
#: Wrong guesses that retire a code.
MAX_ATTEMPTS = 5

#: Codes one address may be sent, per window: (window, limit). Counted from the database.
ADDRESS_SEND_LIMITS: tuple[tuple[timedelta, int], ...] = (
    (timedelta(seconds=60), 1),
    (timedelta(minutes=15), 3),
    (timedelta(hours=24), 10),
)
#: Per client IP, in memory (see the router): sends per hour and per day, verify attempts per hour.
IP_SENDS_PER_HOUR = 10
IP_SENDS_PER_DAY = 30
IP_VERIFIES_PER_HOUR = 30
#: Emails in one UTC day above which each send logs a warning: the free sending plan stops at 100. Counted for the
#: whole Resend account (Auto Author sends from the same one), from the quota Resend reports on each send.
DAILY_VOLUME_WARNING = 80

#: The cookie that binds a code to the browser that asked for it.
CHALLENGE_COOKIE = "email_signin_challenge"
CHALLENGE_NONCE_BYTES = 32

_HMAC_DOMAIN = b"acemusic-email-signin-code\x00"


class EmailSendError(Exception):
    """The email service did not accept the message. The message names no address, code or key."""


class EmailAddressRejected(EmailSendError):
    """The email service refused the recipient (Resend's 422 ``validation_error``, e.g. a blocked test domain).

    The person can fix this by checking the address; any other refusal is ours or the service's.
    """


@dataclass(frozen=True)
class AddressLimit:
    """An address has had too many codes; ``retry_after`` is in whole seconds."""

    retry_after: int


def normalize_email(email: str) -> str:
    """The form addresses are stored and matched in: trimmed and lower-cased (one rule, in the user service).

    Lower-casing the local part is technically lossy, but every mainstream provider
    treats it case-insensitively, and two accounts that differ only in case would be a
    worse problem than the vanishingly rare mailbox that doesn't.
    """
    return user_service.normalize_email(email)


def generate_code() -> str:
    """A uniformly random code of :data:`CODE_DIGITS` digits, leading zeros kept."""
    return f"{secrets.randbelow(10**CODE_DIGITS):0{CODE_DIGITS}d}"


def code_hmac(email: str, code: str, settings: ApiSettings) -> str:
    """The keyed hash stored in place of a code, bound to its address."""
    if not settings.jwt_secret_key:
        raise RuntimeError("ACEMUSIC_API_JWT_SECRET_KEY is not set; cannot key sign-in codes.")
    message = _HMAC_DOMAIN + email.encode("utf-8") + b"\x00" + code.encode("ascii")
    return hmac.new(settings.jwt_secret_key.encode("utf-8"), message, hashlib.sha256).hexdigest()


def hmac_matches(stored: str, candidate: str) -> bool:
    """Constant-time comparison of two code hashes."""
    return hmac.compare_digest(stored.encode("ascii"), candidate.encode("ascii"))


def new_challenge() -> tuple[str, str]:
    """``(nonce, nonce_hash)``: the nonce goes in the browser's cookie, its hash on the code record."""
    nonce = secrets.token_urlsafe(CHALLENGE_NONCE_BYTES)
    return nonce, hash_challenge(nonce)


def hash_challenge(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("utf-8")).hexdigest()


async def address_limit(email: str, now: datetime | None = None) -> AddressLimit | None:
    """The first per-address sending limit ``email`` has reached, or ``None`` if it may be sent a code.

    Counted from the code records, which live a day, so the longest window is always covered.
    shortcut: concurrent starts for one address can both pass these counts. The router's unique
    (address, minute) slot stops all but one in the same UTC minute; two that straddle a minute
    boundary can both send, so the worst case is one extra code milliseconds apart.
    """
    now = now or datetime.now(timezone.utc)
    for window, limit in ADDRESS_SEND_LIMITS:
        since = now - window
        recent = (
            await SigninCode.find(SigninCode.email == email, SigninCode.created_at > since)
            .sort("+created_at")
            .to_list()
        )
        if len(recent) >= limit:
            oldest = _as_utc(recent[len(recent) - limit].created_at)
            return AddressLimit(retry_after=max(1, int((oldest + window - now).total_seconds()) + 1))
    return None


async def sent_today(now: datetime | None = None) -> int:
    """Codes created since midnight UTC, for the sending-volume warning."""
    now = now or datetime.now(timezone.utc)
    midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return await SigninCode.find(SigninCode.created_at >= midnight).count()


def _as_utc(value: datetime) -> datetime:
    """MongoDB hands datetimes back naive (UTC); make them comparable with aware ones."""
    return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _email_text(code: str) -> str:
    minutes = int(CODE_TTL.total_seconds() // 60)
    return (
        f"Your Auto Music Studio sign-in code is {code}\n\n"
        f"Enter it on the sign-in page within {minutes} minutes. It works once.\n\n"
        "If you didn't ask for this code, you can ignore this email: nobody can sign in without it."
    )


def _error_name(response: httpx.Response) -> str | None:
    """Resend's error ``name`` (a fixed identifier like ``validation_error``), or None. Its ``message`` is not read: it
    can quote the address."""
    try:
        body = response.json()
    except ValueError:
        return None
    name = body.get("name") if isinstance(body, dict) else None
    return name if isinstance(name, str) and name.replace("_", "").isalnum() and len(name) <= 64 else None


async def send_code_email(
    to: str,
    code: str,
    idempotency_key: str,
    settings: ApiSettings,
    client: httpx.AsyncClient | None = None,
) -> int | None:
    """Send ``code`` to ``to`` through Resend's HTTP API; return the account's emails so far today, if Resend says.

    Resend reports the whole account's daily use in ``x-resend-daily-quota`` (on the free plan, the only one with a
    daily cap), which counts every sender on the account, not just this app.

    ``idempotency_key`` (the code record's id) makes a retried request send at most one email.
    Raises :class:`EmailSendError` for any failure, including Resend's daily-cap 429; its message
    carries the HTTP status only, never the key, address or code.
    """
    body = {
        "from": settings.email_from,
        "to": [to],
        "subject": f"Your Auto Music Studio sign-in code: {code}",
        "text": _email_text(code),
    }
    if settings.email_reply_to:
        body["reply_to"] = settings.email_reply_to
    headers = {
        "Authorization": f"Bearer {settings.resend_api_key}",
        "Idempotency-Key": idempotency_key,
    }
    url = f"{settings.resend_api_url.rstrip('/')}/emails"
    try:
        if client is not None:
            response = await client.post(url, json=body, headers=headers, timeout=10.0)
        else:
            async with httpx.AsyncClient() as own:
                response = await own.post(url, json=body, headers=headers, timeout=10.0)
    except httpx.HTTPError as exc:
        raise EmailSendError(f"email service unreachable ({type(exc).__name__})") from None
    if not response.is_success:
        name = _error_name(response)
        message = f"email service answered HTTP {response.status_code}" + (f" ({name})" if name else "")
        # Resend's 422 validation_error is its refusal of the recipient (it blocks test domains such as example.com);
        # every field but the address comes from our settings. Other names (missing_required_field...) are ours.
        if response.status_code == 422 and name == "validation_error":
            raise EmailAddressRejected(message)
        raise EmailSendError(message)
    used = response.headers.get("x-resend-daily-quota", "").strip()
    return int(used) if used.isdigit() else None
