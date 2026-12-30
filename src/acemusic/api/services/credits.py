"""Credits service layer (US-9.6).

Module-level async functions (matching the other service modules) for the
credit cost table, atomic balance deduction, and the transaction ledger. The
layer raises plain exceptions, never ``HTTPException``, so it stays
transport-agnostic.
"""

import calendar
import logging
import math
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from functools import partial
from typing import Any

from beanie import PydanticObjectId
from pymongo import DESCENDING, ReturnDocument

from ..models import CreditTransaction, Job, JobStatus, User
from ..models.user import DEFAULT_CREDITS_BALANCE
from ..utils import user_rate_limit
from . import users

logger = logging.getLogger(__name__)

# #694: every price sits above its vendor or compute cost at the worst-case revenue per credit, Enterprise annual
# ($998 for 2,500 credits a month), about $0.032 after Stripe's fees, so no paid plan runs at a loss.
SONG_COST = 1.0
# A short sound takes the same GPU wall clock as a song (about $0.006-0.023 on RunPod, cold start included).
SOUND_COST = 1.0

# US-10.3: each single-source iterative generation runs one ACE-Step (or
# ElevenLabs) job, costing the same as a song generation. The ``sample`` endpoint
# multiplies this base by ``num_clips`` in the router (several outputs); mashup
# costs 2 credits per the documented pricing (it blends multiple sources).
ITERATIVE_COST = 1.0
MASHUP_COST = 2.0
_SINGLE_SOURCE_ITERATIVE_MODES = ("extend", "cover", "remix", "repaint", "sample", "add_vocal")

# US-10.4: full-song chains one extend per planned section, so ``full_song`` costs
# ITERATIVE_COST *per section*; the router multiplies this base by the section
# count (mirroring how ``sample`` multiplies by ``num_clips``).
FULL_SONG_COST = ITERATIVE_COST

_COSTS = {
    "song": SONG_COST,
    "sound": SOUND_COST,
    "mashup": MASHUP_COST,
    "full_song": FULL_SONG_COST,
    **{mode: ITERATIVE_COST for mode in _SINGLE_SOURCE_ITERATIVE_MODES},
}

# US-12.1, repriced by #694 against each vendor's cost per master: Bakuage costs us nothing and is the one service
# offered to everyone; LANDR (about $2.50 a master) and Dolby (unpublished; about $0.20 at its last public rate) are
# for admins only, priced so even they don't run at a loss.
MASTERING_DOLBY_COST = 11.0
MASTERING_LANDR_COST = 130.0
MASTERING_BAKUAGE_COST = 2.0
PUBLIC_MASTERING_SERVICES: tuple[str, ...] = ("bakuage",)

_MASTERING_COSTS = {
    "dolby": MASTERING_DOLBY_COST,
    "landr": MASTERING_LANDR_COST,
    "bakuage": MASTERING_BAKUAGE_COST,
}

# #694: video providers bill per second of rendered video (720p about $0.05-0.06/s, 1080p $0.12-0.24/s, 4K about
# $0.43/s), so a render is priced per minute of the song, rounded up to a whole credit. Kept out of ``_COSTS``
# because video is not a generation mode.
_VIDEO_COSTS_PER_MINUTE = {
    "720p": 156.0,
    "1080p": 375.0,
    "4k": 1350.0,
}
#: A clip that predates duration tracking is billed as this long.
#: shortcut: a guess rather than the clip's real length; probe the audio's duration when one is missing.
VIDEO_ASSUMED_DURATION_S = 240.0

# US-25.1, repriced by #694: a full LoRA fine-tune is 1-2 GPU hours (about $0.70-1.40 on RunPod); LoKr is about
# five minutes (about $0.10). Kept out of ``_COSTS`` because it is not a generation mode.
_VOICE_TRAINING_COSTS = {"lora": 75.0, "lokr": 5.0}

# US-26.1 prices three actions that shipped free. The editing and extraction routers
# had documented them as "non-generative local CPU work, so no credits are deducted";
# the story sets stems 1, MIDI 1, remaster 0.5, so they are billed from now on. That
# reasoning was not wrong — this is a pricing decision, not a correction — and it is a
# change for existing users, called out in the PR rather than slipped in.
#
# Kept out of ``_COSTS``: these are not generation modes, and ``get_cost("stems")``
# would wrongly suggest otherwise.
STEMS_COST = 1.0
MIDI_COST = 1.0
# The DAW pack holds a song's stems and MIDI, so it costs what those two do on their own (owner, 29 Dec 2026), less
# whichever of them the song already has: see daw_pack_cost.
DAW_EXPORT_COST = STEMS_COST + MIDI_COST
REMASTER_COST = 0.5


def daw_pack_cost(*, has_stems: bool, has_midi: bool) -> float:
    """What a DAW pack costs for a song that already has its stems (``has_stems``) or MIDI (``has_midi``).

    The one place the DAW pack's price is decided. Owner, 29 Dec 2026 (the bundle rule): 2 credits, less 1 for each of
    the song's stems and MIDI already bought, so one song's stems, MIDI and pack never total more than 2. A song with
    both costs nothing to pack. (The alternative the owner turned down, always 2, would be ``return DAW_EXPORT_COST``.)
    """
    return DAW_EXPORT_COST - STEMS_COST * has_stems - MIDI_COST * has_midi


# #693: four cover-art options in one OpenAI image request (about $0.05 at gpt-image-2.5-flare medium), priced
# with margin over the worst-case revenue per credit (Enterprise annual, about $0.032).
ARTWORK_COST = 3.0

#: Where a musician out of credits is sent. Relative so it works on any deployment;
#: US-26.4 (credit top-up purchase) is what will make the page do something.
UPGRADE_URL = "/settings/billing"

# History page size for GET /users/me/credits.
HISTORY_LIMIT = 50


#: What one ACE Music song costs (owner, 29 Dec 2026: 3 credits). ACE charges us about 0.15 USD a song.
ACE_SONG_COST = 3.0


def ace_request_cost(versions: int) -> float:
    """What one ACE Music request costs: the one place its price is set. A request makes ``versions`` songs
    (``ace_versions``, decided at one), and each is charged, so raising the setting can never give songs away."""
    return ACE_SONG_COST * max(1, int(versions))


def get_cost(mode: str) -> float:
    """Credit cost of one generation in ``mode``. Raises for unknown modes."""
    try:
        return _COSTS[mode]
    except KeyError:
        raise ValueError(f"Unknown generation mode: {mode!r}") from None


def get_video_cost(resolution: str, duration_s: float | None = None) -> float:
    """Credit cost of one video render at ``resolution`` for a ``duration_s`` song.

    Raises for unknown resolutions. Per minute of song, rounded up to a whole credit (#694). ``duration_s`` may be
    ``None`` (some clips predate duration tracking), and is then billed as ``VIDEO_ASSUMED_DURATION_S``.
    """
    try:
        per_minute = _VIDEO_COSTS_PER_MINUTE[resolution]
    except KeyError:
        raise ValueError(f"Unknown video resolution: {resolution!r}") from None
    seconds = duration_s if duration_s is not None else VIDEO_ASSUMED_DURATION_S
    return float(math.ceil(per_minute * seconds / 60.0))


def get_voice_training_cost(method: str) -> float:
    """Credit cost of training one voice model with ``method`` (``lora`` or ``lokr``). Raises for unknown methods."""
    try:
        return _VOICE_TRAINING_COSTS[method]
    except KeyError:
        raise ValueError(f"Unknown voice training method: {method!r}") from None


def get_mastering_cost(service: str) -> float:
    """Credit cost of one mastering job on ``service``. Raises for unknown services."""
    try:
        return _MASTERING_COSTS[service]
    except KeyError:
        raise ValueError(f"Unknown mastering service: {service!r}") from None


#: Both buckets, defaulted for documents written before either field existed.
_MONTHLY = {"$ifNull": ["$credits_balance", DEFAULT_CREDITS_BALANCE]}
_PURCHASED = {"$ifNull": ["$purchased_credits", 0.0]}


def new_account_balance(free_credits_withheld: str | None, *, pending: bool = False) -> dict[str, float]:
    """The monthly bucket a new account starts with: empty when it was opened without the free credits, or when they
    come later, with its first billed creation (``pending``).

    Kept here, with every other write of the bucket; services/free_credits decides whether it is withheld.
    """
    return {"credits_balance": 0.0} if free_credits_withheld or pending else {}


async def grant_pending_free_credits(user: User) -> bool:
    """Grant a new account's free credits with its first billed request. True when they were deferred to tomorrow.

    Only an account marked ``free_credits_pending`` (opened under the free-credit rules) gets here. A paid plan has its
    own allocation, so the mark is just cleared. The grant is conditioned on the mark, so two first requests racing
    grant once, and the loser gives its slot of the day's ceiling back.
    """
    from . import free_credits, tiers

    if not user.free_credits_pending:
        return False
    collection = User.get_pymongo_collection()
    if tiers.normalise(user.subscription_tier) != tiers.FREE:
        await collection.update_one({"_id": user.id}, {"$set": {"free_credits_pending": False}})
        return False

    now = datetime.now(timezone.utc)
    slot = await free_credits.take_daily_grant(now)
    if slot is None:
        await collection.update_one({"_id": user.id}, {"$set": {"free_credits_deferred_at": now}})
        return True

    allocation = tiers.monthly_allocation(tiers.FREE)
    doc = await collection.find_one_and_update(
        {"_id": user.id, "free_credits_pending": True},
        {
            "$set": {"free_credits_pending": False},
            "$unset": {"free_credits_deferred_at": ""},
            "$inc": {"credits_balance": allocation},
        },
        return_document=ReturnDocument.AFTER,
    )
    if doc is None:
        await free_credits.give_back_daily_grant(slot)
        return False
    try:
        await record_transaction(
            user_id=user.id,
            amount=allocation,
            action_type="free_grant",
            job_id="",
            balance_after=doc["credits_balance"] + doc.get("purchased_credits", 0.0),
        )
    except Exception:
        logger.exception("Credit ledger write failed for the free grant of user %s", user.id)
    return False


def spendable(user: User) -> float:
    """What this musician can actually spend — both buckets (US-26.4).

    Every surface that shows "your balance" must use this. The split between monthly and
    purchased credits is an implementation detail of *when they expire*; a musician
    deciding whether they can afford a song cares only about the total, and showing them
    the monthly bucket alone would under-report what they paid for.
    """
    return (user.credits_balance or 0.0) + (getattr(user, "purchased_credits", 0.0) or 0.0)


def buckets(user: User) -> tuple[float, float]:
    """The monthly and purchased balances separately, for the one surface that needs both.

    The usage dashboard (US-26.5) explains *when* credits expire, which is the one
    question :func:`spendable` deliberately hides. It lives here rather than at the call
    site so the monthly bucket still has exactly one reader — a surface that reached for
    ``credits_balance`` directly would be back to under-reporting what someone paid for.
    """
    return (user.credits_balance or 0.0), (getattr(user, "purchased_credits", 0.0) or 0.0)


def _total(doc: dict) -> float:
    """Spendable credits across both buckets.

    Callers get one number. A musician does not care which bucket paid for a song, and
    every existing caller of :func:`deduct_credits` predates the split.
    """
    return float(doc.get("credits_balance", 0.0) or 0.0) + float(doc.get("purchased_credits", 0.0) or 0.0)


def _affordable(cost: float) -> dict:
    """Filter matching only users whose two buckets together cover ``cost``.

    ``$expr`` rather than a plain range query because the comparison is between a
    constant and a *sum of two fields*. ``$ifNull`` keeps documents predating either
    field matchable — a range filter never matches an absent field, which is the bug the
    backfill below exists to work around.
    """
    return {"_id": None, "$expr": {"$gte": [{"$add": [_MONTHLY, _PURCHASED]}, cost]}}


def _spend_pipeline(cost: float) -> list[dict]:
    """Take from the monthly bucket first, then the purchased one (US-26.4 AC2).

    An aggregation-pipeline update so both decrements happen in **one** atomic operation.
    Reading the balances and writing back would let two concurrent generations each see
    enough credit and overdraw — the race the single ``find_one_and_update`` has always
    prevented, and which the split must not reintroduce.

    Every expression reads the *input* document, so ``take`` is consistent across both
    assignments even though it is spelled out twice.
    """
    take = {"$min": [_MONTHLY, cost]}
    return [
        {
            "$set": {
                "credits_balance": {"$subtract": [_MONTHLY, take]},
                "purchased_credits": {"$subtract": [_PURCHASED, {"$subtract": [cost, take]}]},
            }
        }
    ]


async def grant_purchased_credits(user_id: PydanticObjectId, amount: float) -> float | None:
    """Add ``amount`` to the purchased bucket (US-26.4 AC1). Returns the new total.

    Deliberately not the monthly bucket: the monthly reset tops that one *up to* the
    tier allocation, so credits parked there would be silently swallowed by the next
    reset — which is the whole reason the buckets are separate.
    """
    if amount <= 0:
        raise ValueError("amount must be positive")
    collection = User.get_pymongo_collection()
    doc = await collection.find_one_and_update(
        {"_id": user_id},
        # Pipeline rather than $inc so a document predating the field starts from 0
        # instead of failing; $inc on a missing field would work, but $ifNull keeps this
        # symmetrical with the spend path and immune to a null (rather than absent) value.
        [{"$set": {"purchased_credits": {"$add": [_PURCHASED, amount]}}}],
        return_document=ReturnDocument.AFTER,
    )
    if doc is None:
        return None
    return _total(doc)


# ---------------------------------------------------------------------------
# Credit packs and their refunds
# ---------------------------------------------------------------------------
#
# Each pack bought with a PaymentIntent keeps its state on the user document, under ``topups.<payment intent>``:
# ``credits`` (granted, absent until the grant lands), ``refunded`` and ``amount`` (the charge's refunded total and
# amount, in cents) and ``taken`` (credits taken back so far). The grant and every refund change that state in the
# same atomic update as the purchased bucket, so they can arrive in either order, be redelivered, or race each
# other, and the credits still come out right: no claim on another document can get out of step with the balance.


def _topup_field(payment_intent: str, name: str) -> str:
    if not payment_intent.replace("_", "").isalnum():
        raise ValueError("unexpected PaymentIntent id")
    return f"topups.{payment_intent}.{name}"


def _refunded_share(credits: Any, refunded: Any, amount: Any) -> dict:
    """``credits`` times the refunded fraction of the charge, as an aggregation expression."""
    amount = {"$max": [amount, 1]}
    return {"$multiply": [credits, {"$divide": [{"$min": [refunded, amount]}, amount]}]}


async def grant_topup(user_id: PydanticObjectId, payment_intent: str, credits: float) -> float | None:
    """Grant a pack once per PaymentIntent, less any share a refund that came first has already claimed.

    Returns the credits added, or None if this pack was granted before (or there is no such user).
    """
    if credits <= 0:
        raise ValueError("credits must be positive")
    field = partial(_topup_field, payment_intent)
    share = _refunded_share(credits, {"$ifNull": [f"${field('refunded')}", 0]}, {"$ifNull": [f"${field('amount')}", 1]})
    before = await User.get_pymongo_collection().find_one_and_update(
        {"_id": user_id, field("credits"): {"$exists": False}},
        [
            {
                "$set": {
                    "purchased_credits": {"$add": [_PURCHASED, {"$subtract": [credits, share]}]},
                    field("credits"): credits,
                    field("taken"): share,
                }
            }
        ],
        return_document=ReturnDocument.BEFORE,
    )
    if before is None:
        return None
    state = (before.get("topups") or {}).get(payment_intent) or {}
    refunded, amount = state.get("refunded") or 0, max(state.get("amount") or 1, 1)
    added = credits - credits * min(refunded, amount) / amount
    if added < credits:
        logger.info(
            "Pack %s for %s was refunded before it landed: %s of %s credits granted",
            payment_intent,
            user_id,
            added,
            credits,
        )
    return added


async def refund_topup(
    user_id: PydanticObjectId, payment_intent: str, refunded: int, amount: int
) -> tuple[int, float] | None:
    """Apply a refund of a pack's charge: take back the pack's refunded share, never below zero.

    ``refunded`` is the charge's refunded total so far, so this only ever raises the recorded total, and takes only
    the difference between the new share and what was taken already. Credits already spent stay spent: what the
    purchased bucket cannot cover is counted as taken and logged. A refund that comes before its pack is granted is
    recorded, and the grant subtracts it. Returns ``(cents newly refunded, credits taken)``, or None for no user.
    """
    if amount <= 0 or refunded < 0:
        raise ValueError("refund amounts must be positive")
    field = partial(_topup_field, payment_intent)
    prev_refunded = {"$ifNull": [f"${field('refunded')}", 0]}
    new_refunded = {"$max": [prev_refunded, {"$min": [refunded, amount]}]}
    taken = {"$ifNull": [f"${field('taken')}", 0]}
    # An ungranted pack has no credits yet, so its share is 0 and nothing is taken.
    target = _refunded_share({"$ifNull": [f"${field('credits')}", 0]}, new_refunded, amount)
    delta = {"$max": [0, {"$subtract": [target, taken]}]}
    before = await User.get_pymongo_collection().find_one_and_update(
        {"_id": user_id},
        [
            {
                "$set": {
                    "purchased_credits": {"$max": [0.0, {"$subtract": [_PURCHASED, delta]}]},
                    field("refunded"): new_refunded,
                    field("amount"): amount,
                    field("taken"): {"$add": [taken, delta]},
                }
            }
        ],
        return_document=ReturnDocument.BEFORE,
    )
    if before is None:
        return None
    state = (before.get("topups") or {}).get(payment_intent) or {}
    prev, now = state.get("refunded") or 0, max(state.get("refunded") or 0, min(refunded, amount))
    pack = state.get("credits") or 0.0
    if not pack:
        logger.warning(
            "Refund of %s for %s: no pack granted for it (yet, or it is not a pack); nothing taken",
            payment_intent,
            user_id,
        )
    wanted = max(0.0, pack * now / amount - (state.get("taken") or 0.0))
    monthly, purchased = _before_buckets(before)
    got = min(purchased, wanted)
    if got < wanted:
        logger.warning("Refund for %s: %s credits already spent, %s taken back", user_id, wanted - got, got)
    if got > 0:
        try:
            await record_transaction(
                user_id=user_id,
                amount=-got,
                action_type="pack_refunded",
                job_id="",
                balance_after=monthly + purchased - got,
                purchased_amount=-got,
            )
        except Exception:  # the credits are already taken back; the ledger row is the only thing lost
            logger.exception("Refund took %s credits from %s but its ledger row failed", got, user_id)
    return now - prev, got


async def grant_plan_allocation(user_id: PydanticObjectId, tier: str) -> float:
    """Raise the monthly bucket to ``tier``'s allocation when the plan is bought (#704); return what was added.

    Never lowers it, like the monthly reset, so a balance already above the allocation keeps its surplus. The grant
    covers the current period, so it stamps that period's reset anchor: a lazy reset that read the old anchor (and the
    old tier) then matches nothing and re-reads, instead of adding its top-up on top of this one.
    """
    from . import tiers

    user = await User.get(user_id)
    if user is None:
        return 0.0
    created = user.created_at if user.created_at.tzinfo else user.created_at.replace(tzinfo=timezone.utc)
    allocation = tiers.monthly_allocation(tier)
    monthly = {"$ifNull": ["$credits_balance", DEFAULT_CREDITS_BALANCE]}
    before = await User.get_pymongo_collection().find_one_and_update(
        {"_id": user_id},
        [
            {
                "$set": {
                    "credits_balance": {"$max": [monthly, allocation]},
                    "credits_reset_at": _period_start(created, datetime.now(timezone.utc)),
                }
            }
        ],
        return_document=ReturnDocument.BEFORE,
    )
    if before is None:
        return 0.0
    monthly_before, purchased = _before_buckets(before)
    granted = max(0.0, allocation - monthly_before)
    if granted:
        try:
            await record_transaction(
                user_id=user_id,
                amount=granted,
                action_type="plan_upgrade",
                job_id="",
                balance_after=monthly_before + granted + purchased,
            )
        except Exception:  # the grant landed: failing here would release its claim and let a redelivery grant again
            logger.exception("Plan allocation granted to %s but its ledger row failed", user_id)
    return granted


def _before_buckets(doc: dict) -> tuple[float, float]:
    """The two buckets as the spend pipeline reads them, defaults for absent fields included."""
    monthly = doc.get("credits_balance")
    purchased = doc.get("purchased_credits")
    return (
        DEFAULT_CREDITS_BALANCE if monthly is None else float(monthly),
        0.0 if purchased is None else float(purchased),
    )


async def deduct_credits_split(user_id: PydanticObjectId, cost: float) -> tuple[float, float] | None:
    """Atomically deduct ``cost``; return ``(balance_after, from_purchased)``.

    A single ``find_one_and_update`` filtered on the balance covering ``cost``,
    so two concurrent requests racing over the last credit are serialised by
    MongoDB — exactly one matches and decrements; the loser matches nothing.
    Returns ``None`` if the balance was insufficient (or the user does not exist).

    ``from_purchased`` is the part of ``cost`` the monthly bucket could not cover, so
    the ledger can record it and a refund can put it back where it came from (#422).
    It is computed from the document *before* the update with the same arithmetic as
    the pipeline, so the two cannot disagree.
    """
    # A non-positive cost would invert the operation: the filter always matches and the
    # decrement would *grant* credits. Reject at the boundary.
    if cost <= 0:
        raise ValueError("cost must be positive")
    collection = User.get_pymongo_collection()
    update = ({**_affordable(cost), "_id": user_id}, _spend_pipeline(cost))
    doc = await collection.find_one_and_update(*update, return_document=ReturnDocument.BEFORE)
    if doc is None:
        # Documents predating US-9.6 have no credits_balance field, and a $gte
        # range filter never matches an absent field — without a backfill every
        # legacy account would be rejected while /users/me/credits shows the
        # (Pydantic-level) default. Materialise the default and retry once.
        # Concurrent backfills are harmless: $set of the same constant, gated
        # on the field still being absent, is idempotent.
        await collection.update_one(
            {"_id": user_id, "credits_balance": {"$exists": False}},
            {"$set": {"credits_balance": DEFAULT_CREDITS_BALANCE}},
        )
        # Retry unconditionally: a concurrent request may have won the backfill
        # (our update matched nothing), yet the now-present balance can still
        # cover this deduction. A genuinely insufficient balance just fails the
        # retry the same way it failed the first attempt.
        doc = await collection.find_one_and_update(*update, return_document=ReturnDocument.BEFORE)
    if doc is None:
        return None
    monthly, purchased = _before_buckets(doc)
    take = min(monthly, cost)
    return (monthly - take) + (purchased - (cost - take)), cost - take


async def deduct_credits(user_id: PydanticObjectId, cost: float) -> float | None:
    """Atomically deduct ``cost``; return the balance after, or ``None`` if unaffordable.

    The one-number form of :func:`deduct_credits_split`, for callers that do not ledger
    the charge themselves.
    """
    deducted = await deduct_credits_split(user_id, cost)
    return None if deducted is None else deducted[0]


async def refund_credits(
    user_id: PydanticObjectId,
    cost: float,
    *,
    action_type: str,
    job_id: str,
    purchased_amount: float | None = None,
) -> None:
    """Compensating credit for a deduction, ledgered (US-26.1), bucket for bucket (#422).

    ``action_type`` and ``job_id`` are keyword-*required* on purpose. This used to
    move the balance and write nothing, so most refunds were invisible in the
    history and the ledger could not answer "how much has this job been paid back?".
    Both now have one answer, in one place, because
    :func:`refund_failed_job` depends on the ledger being complete.

    ``job_id`` may be ``""``: the request paths refund when job creation itself
    failed, so there is no id to attribute the movement to.

    ``purchased_amount`` is how much of ``cost`` returns to the purchased bucket. Left
    ``None``, it is read off the job's ledger: each bucket gets back the share it still
    has outstanding, so a full refund is the exact inverse of the charge and a partial
    one is a proportional slice — never more purchased credit than the job still owes,
    so two partial refunds cannot return it twice. The monthly reset tops ``credits_balance``
    *up to* the allocation, so purchased credit refunded as monthly would silently eat the
    next grants. With no ``job_id`` there is nothing to read, and the credit goes to the
    monthly bucket as it always did.
    """
    # Symmetric guard: a non-positive "refund" would silently deduct.
    if cost <= 0:
        raise ValueError("cost must be positive")
    if purchased_amount is None:
        purchased_amount = await _purchased_share(job_id, cost)
    if not 0 <= purchased_amount <= cost:
        raise ValueError("purchased_amount must be between 0 and cost")

    # find_one_and_update rather than update_one + re-read: the balance recorded on
    # the ledger row has to be the one this movement produced, not whatever a
    # concurrent charge left behind a moment later.
    doc = await User.get_pymongo_collection().find_one_and_update(
        {"_id": user_id},
        {"$inc": {"credits_balance": cost - purchased_amount, "purchased_credits": purchased_amount}},
        return_document=ReturnDocument.AFTER,
    )

    if doc is None:
        # No user, so no balance moved — recording a movement would be a lie.
        logger.warning("Refund of %s credits skipped: user %s not found", cost, user_id)
        return

    await record_transaction(
        user_id=user_id,
        amount=cost,
        action_type=action_type,
        job_id=job_id,
        # Both buckets: a musician's "balance after" is what they can spend, and with
        # purchased credits in play `credits_balance` alone would understate it. History
        # rows are meant to be self-describing without replaying the ledger.
        balance_after=_total(doc),
        purchased_amount=purchased_amount,
    )


async def _purchased_share(job_id: str, cost: float) -> float:
    """How much of a ``cost`` refund belongs to the purchased bucket, per the job's ledger."""
    owed, owed_purchased = await _owed_for_job(job_id)
    if owed <= 0:
        return 0.0
    return min(owed_purchased, cost * owed_purchased / owed)


class InsufficientCreditsError(Exception):
    """The balance cannot cover an action. Carries what the 402 needs to say."""

    def __init__(self, balance: float, required: float) -> None:
        super().__init__(f"This action needs {required} credits; balance is {balance}.")
        self.balance = balance
        self.required = required


class FreeCreditsTomorrowError(InsufficientCreditsError):
    """The account's free credits are due but today's site-wide ceiling is reached, and it has nothing else to spend."""


async def charge_and_create(
    *,
    user_id: PydanticObjectId,
    cost: float,
    action_type: str,
    create: "Callable[[], Awaitable[Job]]",
    existing: "Callable[[], Awaitable[Job | None]] | None" = None,
) -> "Job":
    """Deduct ``cost``, create the job, and ledger the charge — or leave nothing behind.

    Every billed action that queues one job charges through here (batch mastering,
    which splits one deduction across many jobs, is the exception). The steps have to
    happen right, and in order:

    * deduct **atomically** — the balance-conditioned update is the concurrency guard,
      so two requests racing over the last credit cannot both win;
    * compensate on *any* failure to create the job, ``BaseException`` included, so a
      cancelled request does not leave someone charged for work that will never run;
    * ledger the charge **last**, and only best-effort — the credit is taken and the
      job is dispatched by then, so failing the request would invite a retry that
      charges twice. A missing history row is the cheaper loss.

    ``cost <= 0`` skips the money entirely, so a free action can share this path.

    A banned account is refused here, before any money moves (US-27.3): most job routes
    authenticate on the access token alone, which outlives a ban by up to its TTL.

    ``existing`` finds a job already queued or running for the same work (the same song's stems, say). When there is
    one, it is returned and nothing is charged: a second request (a double click) must not pay again for work already
    paid for. It is asked before the charge and once more just before the job is made, so a job queued in between
    still returns its credits.
    """
    # #341: a billed job counts against the requester's generation limit, before anything is charged. A free action
    # (a crop or speed edit costs 0) is an ordinary write.
    user = await User.get(user_id)
    if user is not None:
        users.reject_banned(user)
    if existing is not None and (already := await existing()) is not None:
        return already
    if cost > 0:
        user_rate_limit.check_generation()
    if cost <= 0:
        return await create()

    deferred = await grant_pending_free_credits(user) if user is not None else False
    deducted = await deduct_credits_split(user_id, cost)

    if deducted is None:
        user = await User.get(user_id)
        error = FreeCreditsTomorrowError if deferred else InsufficientCreditsError
        raise error(
            balance=spendable(user) if user is not None else 0.0,
            required=cost,
        )
    balance_after, from_purchased = deducted

    try:
        await User.get_pymongo_collection().update_one(
            {"_id": user_id}, {"$set": {"last_active_at": datetime.now(timezone.utc)}}
        )
        already = await existing() if existing is not None else None
        job = already if already is not None else await create()
    except BaseException:
        # Not yet ledgered, so this reversal must not be either — see
        # reverse_unrecorded_charge.
        await reverse_unrecorded_charge(user_id, cost, purchased_amount=from_purchased)
        raise
    if already is not None:
        # Queued by another request since the first look: that one paid.
        await reverse_unrecorded_charge(user_id, cost, purchased_amount=from_purchased)
        return already

    try:
        await record_transaction(
            user_id=user_id,
            amount=-cost,
            action_type=action_type,
            job_id=str(job.id),
            balance_after=balance_after,
            purchased_amount=-from_purchased,
        )
    except Exception:
        logger.exception("Credit ledger write failed for job %s (user %s)", job.id, user_id)

    return job


async def reverse_unrecorded_charge(user_id: PydanticObjectId, cost: float, *, purchased_amount: float = 0.0) -> None:
    """Undo a deduction whose ledger row was never written — balance only, no row.

    The request paths deduct, create the job, and ledger the charge **last**. So when
    their compensating ``except`` runs, the charge was never recorded, and writing a
    refund row would leave a lone positive movement in the history: a credit the user
    appears to have been granted out of nowhere. A deduction and its reversal that
    both leave no trace are, correctly, invisible.

    Everywhere the charge *was* ledgered, use :func:`refund_credits` instead, so the
    money that moved is money the user can see.

    ``purchased_amount`` is the ``from_purchased`` the deduction reported: there is no
    ledger row to derive it from, so the caller has to hand it back (#422).
    """
    if cost <= 0:
        raise ValueError("cost must be positive")
    if not 0 <= purchased_amount <= cost:
        raise ValueError("purchased_amount must be between 0 and cost")

    await User.get_pymongo_collection().update_one(
        {"_id": user_id},
        {"$inc": {"credits_balance": cost - purchased_amount, "purchased_credits": purchased_amount}},
    )


async def _owed_for_job(job_id: str) -> tuple[float, float]:
    """``(owed, owed_purchased)``: what is still owed back for ``job_id``, and how much of
    that came from the purchased bucket.

    Charges are negative and refunds positive in the ledger, so each sum is the net
    movement and its negation the outstanding debt. Clamped at zero — a job refunded
    past what it was charged owes nothing, and feeding a negative back into
    :func:`refund_credits` would charge the user instead. The purchased part is also
    clamped to the whole: a refund row predating the split reduces the total without
    reducing the purchased figure.
    """
    if not job_id:
        return 0.0, 0.0

    rows = await CreditTransaction.find(CreditTransaction.job_id == job_id).to_list()
    owed = max(0.0, -sum(row.amount for row in rows))
    return owed, min(owed, max(0.0, -sum(row.purchased_amount for row in rows)))


async def amount_owed_for_job(job_id: str) -> float:
    """What is still owed back for ``job_id``: charges taken, less refunds already made."""
    return (await _owed_for_job(job_id))[0]


async def refund_failed_job(job) -> None:
    """Give back whatever a failed job was charged and has not already been returned.

    Idempotent by construction: the refund it writes is itself a ledger row, so a
    second call finds nothing owed. That is what lets the blanket "refund on failure"
    coexist with the handlers that already refund their own partial work (full-song
    sections, mastering pre-flight, voice training) without paying twice.

    A free job — an edit, an export — has no charges and so gets nothing, rather than
    having credits minted for it.
    """
    if job.status is not JobStatus.FAILED:
        # Refunding a job that succeeded would be a straight giveaway; refuse rather
        # than trust the caller wired this to the right lifecycle transition.
        raise ValueError(f"refund_failed_job called for a {job.status.value} job ({job.id})")

    owed, owed_purchased = await _owed_for_job(str(job.id))
    # What the job delivered before it failed is kept (``Job.kept_credits``): a DAW pack that stored the song's stems
    # keeps their price, as if they had been bought on their own, and refunds the rest. The purchased part is
    # returned first, so purchased credits are never the ones kept.
    owed = max(0.0, owed - (getattr(job, "kept_credits", 0.0) or 0.0))
    owed_purchased = min(owed_purchased, owed)

    if owed <= 0:
        return

    await refund_credits(
        job.user_id,
        owed,
        action_type=f"{job.job_type}_refund",
        job_id=str(job.id),
        purchased_amount=owed_purchased,
    )


async def record_transaction(
    *,
    user_id: PydanticObjectId,
    amount: float,
    action_type: str,
    job_id: str,
    balance_after: float,
    purchased_amount: float = 0.0,
) -> CreditTransaction:
    """Append one movement to the credit ledger.

    ``purchased_amount`` is the signed part of ``amount`` that moved the purchased bucket
    (#422); a charge passes ``-from_purchased`` from :func:`deduct_credits_split`. The sign
    is easy to get backwards at a new call site, so a row whose purchased part points the
    other way, or exceeds the whole, is refused rather than ledgered.
    """
    if purchased_amount * amount < 0 or abs(purchased_amount) > abs(amount):
        raise ValueError("purchased_amount must have the sign of amount and not exceed it")
    txn = CreditTransaction(
        user_id=user_id,
        amount=amount,
        action_type=action_type,
        job_id=job_id,
        balance_after=balance_after,
        purchased_amount=purchased_amount,
    )
    await txn.insert()
    return txn


async def get_recent_transactions(user_id: PydanticObjectId, limit: int = HISTORY_LIMIT) -> list[CreditTransaction]:
    """The user's most recent credit movements, newest first.

    ``_id`` breaks ties: BSON datetimes have millisecond resolution, so two
    movements in the same millisecond would otherwise sort unstably.
    """
    return (
        await CreditTransaction.find(CreditTransaction.user_id == user_id)
        .sort([("created_at", DESCENDING), ("_id", DESCENDING)])
        .limit(limit)
        .to_list()
    )


# ---------------------------------------------------------------------------
# Monthly allocation (US-26.2 AC5)
# ---------------------------------------------------------------------------


def next_reset_due(last_reset: datetime, anniversary_day: int | None = None) -> datetime:
    """One month after ``last_reset``, anchored to ``anniversary_day``.

    Anchored to the signup anniversary rather than the calendar month, so nobody gains or
    loses a partial period by signing up on the 3rd.

    ``anniversary_day`` is passed separately because clamping must not stick: an account
    created on the 31st clamps to the 28th in February and has to return to the 31st in
    March. Deriving the day from ``last_reset`` alone would strand it on the 28th forever.
    """
    day = anniversary_day or last_reset.day
    year, month = (last_reset.year + 1, 1) if last_reset.month == 12 else (last_reset.year, last_reset.month + 1)

    # A month shorter than the anniversary day takes its last day instead — February
    # must not be skipped, and must not spill into March.
    return last_reset.replace(year=year, month=month, day=min(day, calendar.monthrange(year, month)[1]))


async def apply_monthly_reset(user: User) -> User:
    """Top ``user`` back up to their tier's monthly allocation if a period has elapsed.

    Lazy, on read, rather than scheduled: a cron that misses its window leaves someone
    short until the next one, and there is no window to miss if the answer is derived from
    the dates every time it is asked for.

    Three things it deliberately does **not** do:

    * **Claw back.** A balance above the allocation is left alone — a top-up purchase
      (US-26.4) must not be confiscated by the monthly reset.
    * **Pay for missed periods.** Someone away six months returns to one month's
      allowance, not six.
    * **Pay accounts that predate the field.** ``credits_reset_at is None`` means "never
      run", which is backfilled from the anniversary rather than treated as infinitely
      overdue — otherwise every existing account collects a windfall on next read.
    """
    from . import tiers

    now = datetime.now(timezone.utc)
    created = user.created_at if user.created_at.tzinfo else user.created_at.replace(tzinfo=timezone.utc)

    collection = User.get_pymongo_collection()

    if user.credits_reset_at is None:
        # Backfill without granting. Anchored to the CURRENT period, not to created_at:
        # for an account older than a month, created_at is already overdue, so the very
        # next read would pay out the windfall this branch exists to prevent. Found by
        # codex review — the original test used a days-old account, where the two are
        # the same date and the bug cannot show.
        #
        # Only the anchor is written, and only while it is still unset. A full save()
        # would push the whole stale document back — including a balance read before a
        # concurrent deduction landed, silently reverting the charge. Every new account
        # takes this branch on its first read, which is exactly when it is likeliest to
        # be spending its first credit.
        anchor = _period_start(created, now)
        await collection.update_one({"_id": user.id, "credits_reset_at": None}, {"$set": {"credits_reset_at": anchor}})
        user.credits_reset_at = anchor
        return user

    last = user.credits_reset_at
    last = last if last.tzinfo else last.replace(tzinfo=timezone.utc)

    if now < next_reset_due(last, anniversary_day=created.day):
        return user

    from . import free_credits

    # An account opened without the free credits (services/free_credits) isn't topped up to them either.
    allocation = tiers.monthly_allocation(user.subscription_tier) if free_credits.gets_free_allocation(user) else 0.0
    # A free-plan account that hasn't been used in a while isn't topped up: dormant accounts hold nothing. Nor is one
    # whose first free credits are still to come (pending): those arrive with its first creation, under the daily
    # ceiling, and a refill now would give it two allocations.
    if (
        allocation
        and tiers.normalise(user.subscription_tier) == tiers.FREE
        and (user.free_credits_pending or not await free_credits.recently_active(user, now))
    ):
        allocation = 0.0
    # Stamp the period we are *entering*, not `now`: a reset read a week late still
    # anchors to the anniversary rather than drifting the schedule forward each month.
    entering = _period_start(created, now)
    # No claw-back, so a balance already at or above the allocation moves only the anchor.
    granted = max(0.0, allocation - user.credits_balance)

    # Filtered on the anchor we read, so two concurrent reads of an overdue account
    # serialise: one moves it and grants, the other matches nothing and grants nothing.
    # Without it both would pass the due check and write two monthly_reset rows for one
    # period. $inc rather than $set on the balance for the same reason deduct_credits
    # uses it — a charge landing mid-reset composes instead of being overwritten.
    update: dict[str, dict[str, object]] = {"$set": {"credits_reset_at": entering}}
    if granted:
        update["$inc"] = {"credits_balance": granted}

    doc = await collection.find_one_and_update(
        {"_id": user.id, "credits_reset_at": user.credits_reset_at},
        update,
        return_document=ReturnDocument.AFTER,
    )

    if doc is None:
        # Lost the race. The winner applied this same period's reset, so re-read rather
        # than reporting the stale balance we came in with.
        return await User.get(user.id) or user

    user.credits_reset_at = entering
    user.credits_balance = doc["credits_balance"]

    if not granted:
        return user

    try:
        await record_transaction(
            user_id=user.id,
            amount=granted,
            action_type="monthly_reset",
            job_id="",
            # Both buckets, like every other row type. A monthly_reset row reporting
            # only the monthly bucket would under-report against its neighbours.
            balance_after=spendable(user),
        )
    except Exception:  # pragma: no cover - a missing history row must not undo the grant
        logger.exception("Monthly reset applied for %s but its ledger row failed", user.id)

    return user


def _period_start(created: datetime, now: datetime) -> datetime:
    """The anniversary date of the period ``now`` falls in."""
    day = min(created.day, calendar.monthrange(now.year, now.month)[1])
    start = created.replace(year=now.year, month=now.month, day=day)

    if start > now:
        # Before this month's anniversary, so the current period began last month.
        previous = start.replace(day=1) - timedelta(days=1)
        day = min(created.day, calendar.monthrange(previous.year, previous.month)[1])
        start = created.replace(year=previous.year, month=previous.month, day=day)

    return start
