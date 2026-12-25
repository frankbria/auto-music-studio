"""One-time email sign-in code (email code sign-in).

The code itself is never stored: only an HMAC of it, keyed with the server secret,
because a plain hash of a 6-digit number can be reversed by trying all million.
``challenge_hash`` is the SHA-256 of a nonce held in an HttpOnly cookie by the browser
that asked, so a code can only be completed in that browser.

Records are short-lived by design. ``expires_at`` ends a code's usefulness after ten
minutes; ``delete_at`` removes the record itself within a day via a TTL index. The day
of records is also what the per-address sending limits count, so they survive a
restart or a second API worker, unlike in-memory counters.
"""

from datetime import datetime

from beanie import Document
from pydantic import Field
from pymongo import ASCENDING, IndexModel

from .common import utcnow


class SigninCode(Document):
    """A sign-in code sent to ``email`` (stored lower-cased)."""

    email: str
    code_hmac: str
    challenge_hash: str
    expires_at: datetime
    delete_at: datetime
    #: Wrong guesses so far; the code is retired at the cap.
    attempts: int = 0
    #: Set once, atomically, when the code is accepted: a code signs in at most once.
    used_at: datetime | None = None
    #: A newer code for the same address, or too many wrong guesses, retired this one.
    superseded: bool = False
    created_at: datetime = Field(default_factory=utcnow)
    #: The UTC minute the code was created in (seconds since the epoch // 60). Unique per
    #: address, so concurrent requests can't each slip a code past the one-a-minute limit.
    send_slot: int = 0

    class Settings:
        name = "signin_codes"
        indexes = [
            IndexModel([("email", ASCENDING), ("send_slot", ASCENDING)], unique=True, name="email_send_slot_unique"),
            # The live-code lookup and the per-address sending limits both start here.
            IndexModel([("email", ASCENDING), ("created_at", ASCENDING)]),
            # The daily volume count reads codes by creation time alone.
            IndexModel([("created_at", ASCENDING)]),
            # TTL: MongoDB deletes the record once ``delete_at`` has passed.
            IndexModel([("delete_at", ASCENDING)], expireAfterSeconds=0),
        ]
