"""How many new accounts one network opened on one UTC day, for the free-credit rules (issue #878).

Stored, not in memory, so the count survives a deploy and is shared by every API worker.

What a document holds, and nothing more:

* ``key``: a keyed hash (HMAC-SHA256 with the server secret) of the network address and the UTC day. A plain
  hash of an IPv4 address can be reversed by hashing all four billion; this can't without the secret, and
  because the day is in it, one network gets an unrelated key each day.
* ``count``: new accounts opened from that network that day.
* ``expire_at``: the start of the next UTC day plus an hour; a TTL index deletes the document then.

No IP address in any readable form, no account, no user agent: the count can't say which accounts came from where.
"""

from datetime import datetime

from beanie import Document
from pymongo import ASCENDING, IndexModel


class SignupNetworkCount(Document):
    """New accounts opened from one network on one UTC day, under a keyed hash."""

    key: str
    count: int = 0
    expire_at: datetime

    class Settings:
        name = "signup_network_counts"
        indexes = [
            IndexModel([("key", ASCENDING)], unique=True, name="key_unique"),
            # TTL: MongoDB deletes the document once ``expire_at`` has passed.
            IndexModel([("expire_at", ASCENDING)], expireAfterSeconds=0),
        ]
