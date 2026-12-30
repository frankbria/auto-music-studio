"""Which songs go to Modal, the backup song engine (``modal_client``), and how many a day.

Until the automatic failover is built and switched on, a song goes to Modal only when it comes from a user listed in
``modal_force_user_ids``: QA's account, for the go-live checks (one real song, the refund path, Modal's logs). Those
songs skip RunPod, at the usual price. Sounds, edits and songs with a custom voice never go to Modal.

The daily cap (``modal_daily_job_cap``) counts the songs sent to Modal since midnight UTC; over it, a song is refused
before the charge. Each song takes its place with one atomic update of that day's counter, so requests arriving
together can't pass the cap between them; a request that fails before its job is made gives its place back. The owner's
Modal budget is the hard stop behind it.

A song naming a model Modal hasn't loaded (``modal_models``) is refused before the charge too, since ACE-Step would
quietly make it with its primary model.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timezone

from fastapi import HTTPException, status
from pymongo.errors import DuplicateKeyError

from ..models import Job
from ..settings import ApiSettings
from .routing import ComputeTarget, no_engine_detail

logger = logging.getLogger(__name__)

COMPUTE_TARGET = ComputeTarget.MODAL.value


def log_at_startup(settings: ApiSettings) -> None:
    """Say at start whether Modal is set up and for how many forced users, never its token."""
    forced = len(settings.modal_force_user_set)
    if not settings.modal_ready:
        if settings.modal_failover_enabled:
            logger.warning("Modal failover is switched on but Modal has no token: it is off")
        logger.info("Modal: off%s", " (forced users listed, but no token)" if forced else "")
        return
    logger.info(
        "Modal: ready, failover %s, %d forced user(s), cap %d songs a day",
        "on" if settings.modal_failover_on else "off",
        forced,
        settings.modal_daily_job_cap,
    )


def forced(settings: ApiSettings, user_id: object, *, mode: str, voice_model_id: object) -> bool:
    """Whether this request goes straight to Modal: a song with no custom voice, from a listed user."""
    return mode == "song" and voice_model_id is None and str(user_id) in settings.modal_force_user_set


#: One document a day, ``{"_id": "YYYY-MM-DD", "sent": n}``: the songs sent to Modal that day (UTC).
DAILY_COUNTS = "modal_daily_counts"


def _counts():
    return Job.get_pymongo_collection().database[DAILY_COUNTS]


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


async def sent_today() -> int:
    """Songs sent to Modal since midnight UTC."""
    doc = await _counts().find_one({"_id": _today()})
    return int(doc["sent"]) if doc else 0


def _unavailable(settings: ApiSettings) -> HTTPException:
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=no_engine_detail(settings))


def refuse_unless_available(settings: ApiSettings, model: str | None) -> None:
    """503 before the charge when Modal has no token, or the song names a model Modal hasn't loaded."""
    if not settings.modal_ready:
        logger.error("A song was routed to Modal, but Modal has no token: refused before the charge")
        raise _unavailable(settings)
    if model is not None and model not in settings.modal_model_set:
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"The {model} model isn't available right now. You haven't been charged.",
        )


async def _reserve(cap: int) -> str | None:
    """Take one of today's places, atomically; the day it was taken on, or None when the cap is reached.

    The upsert collides with the day's document either at the cap or when another song made that document first (the
    day's first songs arriving together). One update without the upsert tells them apart.
    """
    day = _today()
    under_cap = {"_id": day, "sent": {"$lt": cap}}
    try:
        await _counts().find_one_and_update(under_cap, {"$inc": {"sent": 1}}, upsert=True)
    except DuplicateKeyError:
        if await _counts().find_one_and_update(under_cap, {"$inc": {"sent": 1}}) is None:
            return None
    return day


async def take_place(cap: int) -> bool:
    """Take one of today's places for a song the failover moves to Modal; False when the cap is reached."""
    return cap > 0 and await _reserve(cap) is not None


@asynccontextmanager
async def daily_place(settings: ApiSettings) -> AsyncIterator[None]:
    """Hold one of today's places for the song made inside; 503 before the charge when the cap is reached.

    The place is given back if the block raises (the charge refused, the job not made).
    """
    cap = settings.modal_daily_job_cap
    day = await _reserve(cap) if cap > 0 else None
    if day is None:
        logger.error("Modal's daily cap (%d songs) is reached: refused before the charge", cap)
        raise _unavailable(settings)
    try:
        yield
    except BaseException:
        await _counts().update_one({"_id": day}, {"$inc": {"sent": -1}})
        raise
