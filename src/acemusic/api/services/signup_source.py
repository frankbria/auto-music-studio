"""Which links bring the people who sign up: first-party, for the owner's own report.

The web app keeps the source, medium and campaign of the first link that names one (its ``utm_`` query values) in
the first-party cookie :data:`COOKIE` for 30 days. A new account records it as ``User.signup_source``; an existing
account is never changed. Nothing here goes to an advertiser or any other party.

The cookie is written by the browser, so its values are only accepted when each is short and plain.
"""

import re
from datetime import timedelta

from fastapi import Request
from pydantic import BaseModel

from ..models import BillingEvent, Job, SignupSource, User
from ..models.common import utcnow

COOKIE = "ams_src"

_VALUE = re.compile(r"^[a-z0-9._-]{1,64}$")
#: The report's label for accounts that arrived with no named source.
DIRECT = "direct"


def parse(raw: str | None) -> SignupSource | None:
    """The source a cookie value names (``source|medium|campaign``, the last two optional), or None if it isn't one."""
    if not raw or len(raw) > 200:
        return None
    parts = raw.split("|")
    if len(parts) > 3:
        return None
    source, medium, campaign = (parts + ["", ""])[:3]
    if not _VALUE.match(source):
        return None
    for extra in (medium, campaign):
        if extra and not _VALUE.match(extra):
            return None
    return SignupSource(source=source, medium=medium or None, campaign=campaign or None)


def from_request(request: Request) -> SignupSource | None:
    return parse(request.cookies.get(COOKIE))


class SourceRow(BaseModel):
    source: str
    medium: str | None
    campaign: str | None
    #: Accounts opened in the window from this source.
    signups: int
    #: Of those, how many have made at least one song.
    made_a_song: int
    #: Of those, how many have paid for anything (a plan or a credit pack).
    paid: int


async def report(days: int) -> list[SourceRow]:
    """Accounts opened in the last ``days`` days, by the link that brought them, most sign-ups first."""
    since = utcnow() - timedelta(days=days)
    users = (
        await User.get_pymongo_collection()
        .find({"created_at": {"$gte": since}}, {"_id": 1, "signup_source": 1})
        .to_list(None)
    )
    ids = [u["_id"] for u in users]
    made = set(await Job.get_pymongo_collection().distinct("user_id", {"user_id": {"$in": ids}})) if ids else set()
    paid = (
        set(
            await BillingEvent.get_pymongo_collection().distinct(
                "user_id", {"user_id": {"$in": ids}, "status": "paid", "amount_cents": {"$gt": 0}}
            )
        )
        if ids
        else set()
    )

    rows: dict[tuple[str, str | None, str | None], list[int]] = {}
    for u in users:
        src = u.get("signup_source") or {}
        key = (src.get("source") or DIRECT, src.get("medium"), src.get("campaign"))
        counts = rows.setdefault(key, [0, 0, 0])
        counts[0] += 1
        counts[1] += u["_id"] in made
        counts[2] += u["_id"] in paid
    return sorted(
        (
            SourceRow(source=s, medium=m, campaign=c, signups=n, made_a_song=song, paid=p)
            for (s, m, c), (n, song, p) in rows.items()
        ),
        key=lambda r: (-r.signups, r.source, r.medium or "", r.campaign or ""),
    )
