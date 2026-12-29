"""Which songs go to Modal, the backup song engine (``modal_client``), and how many a day.

Until the automatic failover is built and switched on, a song goes to Modal only when it comes from a user listed in
``modal_force_user_ids``: QA's account, for the go-live checks (one real song, the refund path, Modal's logs). Those
songs skip RunPod, at the usual price. Sounds, edits and songs with a custom voice never go to Modal.

The daily cap (``modal_daily_job_cap``) counts the songs sent to Modal since midnight UTC; over it, a song is refused
before the charge. The owner's Modal budget is the hard stop behind it.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timezone

from beanie.operators import Or
from fastapi import HTTPException, status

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


async def sent_today() -> int:
    """Songs sent to Modal since midnight UTC: made there from the start (forced), or moved there today."""
    midnight = datetime.combine(datetime.now(timezone.utc).date(), time.min, tzinfo=timezone.utc)
    return await Job.find(
        Job.compute_target == COMPUTE_TARGET,
        Or(Job.created_at >= midnight, Job.failover_at >= midnight),
    ).count()


async def refuse_unless_available(settings: ApiSettings) -> None:
    """503 before the charge when Modal has no token or today's cap is reached, in the words any other song engine
    being unavailable uses."""
    if not settings.modal_ready:
        logger.error("A song was routed to Modal, but Modal has no token: refused before the charge")
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=no_engine_detail(settings))
    if await sent_today() >= settings.modal_daily_job_cap:
        logger.error("Modal's daily cap (%d songs) is reached: refused before the charge", settings.modal_daily_job_cap)
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=no_engine_detail(settings))
