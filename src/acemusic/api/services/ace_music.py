"""ACE Music v1.1 Preview: ACE's hosted song model, offered as a paid model beside ACE-Step (owner, 29 Dec 2026).

* **The switch:** off unless ``ACEMUSIC_API_ACE_ENABLED`` is true and ``ACE_API_KEY`` is set
  (:attr:`ApiSettings.ace_ready`). Off, the model shows as coming soon and a request for it is refused before any
  charge.
* **Who:** paid plans only (:attr:`Capability.ACE_MUSIC`).
* **Price:** :func:`credits.ace_request_cost`: 3 credits for each of the ``ace_versions`` songs a request makes.
* **Checks before the charge:** :func:`check_request` (ACE's own limits, so ACE never refuses what we charged
  for) and :func:`refuse_when_busy` (ACE runs one song at a time on a small top-up, so past ``ace_queue_cap``
  requests waiting, new ones are refused rather than charged and left in a long line).
* **Running:** the job processor gives ACE jobs their own worker lane (``compute_target="ace"``), so they never
  hold the shared slots other jobs need, and claims one only while ACE has a free slot.
"""

from __future__ import annotations

import logging

from fastapi import HTTPException, status

from acemusic import ace_music_client

from ..models import Job, JobStatus
from ..settings import ApiSettings

logger = logging.getLogger(__name__)

#: The model's key in our model menu and job params.
MODEL_KEY = "ace-music-v1.1"
#: What ACE calls it.
ACE_MODEL = ace_music_client.V1_1_PREVIEW
DISPLAY_NAME = "ACE Music v1.1 Preview"
DESCRIPTION = "ACE Music's hosted model: songs from 30 seconds to 4 minutes."
COMPUTE_TARGET = "ace"

# Owner wording (approved 29 Dec 2026).
BUSY_DETAIL = (
    "ACE Music is busy right now. You haven't been charged. Try again in a few minutes, or choose another model."
)
DURATION_DETAIL = "ACE Music makes songs from 30 seconds to 4 minutes long."
LENGTH_DETAIL = "For ACE Music, keep the prompt and style under 2,000 characters and the lyrics under 5,000."
# Wording for the lead and advisor to confirm (29 Dec 2026): ACE writes no lyrics, and takes no tempo, key, time
# signature or seed (acemusic.ai/api-docs/generate-song), so these are refused before the charge, not dropped.
LYRICS_NEEDED_DETAIL = (
    "ACE Music needs lyrics for a song with vocals. Add lyrics, choose Instrumental, or choose another model to have"
    " lyrics written for you."
)
CONTROLS_DETAIL = (
    "ACE Music doesn't take a set tempo, key, time signature or seed. Clear those settings, or choose another model."
)
VOICE_DETAIL = "Custom voices don't work with ACE Music. Choose another model to sing in your voice."
VOICE_TRAINING_DETAIL = "This recording was made with ACE Music, whose songs can't be used to train a voice."

#: Request settings ACE has no parameter for that are left out of an ACE job, so a clip never records them as used.
#: ACE sings in the language of the lyrics, and its sampling steps are its own; tempo, key, time signature and seed
#: ask for a particular result, so those are refused instead (:func:`check_request`).
NOT_SENT = ("vocal_language", "inference_steps")

#: Our own song length cap (4 minutes) is below ACE's (6), so ours is the upper bound.
DURATION_MAX = 240


def log_at_startup(settings: ApiSettings) -> None:
    """Say at start whether ACE Music is on, never its key."""
    logger.info(
        "ACE Music: %s", "on" if settings.ace_ready else ("switched on but no key" if settings.ace_enabled else "off")
    )


def caption(prompt: str, style: str | None) -> str:
    """ACE's ``caption``: the prompt, then the style when there is one."""
    style = (style or "").strip()
    return f"{prompt.strip()}\n\nStyle: {style}" if style else prompt.strip()


def check_request(
    *,
    mode: str,
    prompt: str,
    style: str | None,
    lyrics: str | None,
    duration: float | None,
    instrumental: bool = False,
    bpm: int | str | None = None,
    key: str | None = None,
    time_signature: str | None = None,
    seed: int | None = None,
) -> None:
    """Refuse, before the charge, a request ACE would refuse or couldn't honour: 422 with a plain reason.

    ACE makes an instrumental whenever there are no lyrics, so a song with vocals and no lyrics is refused rather
    than charged and made without them. Tempo, key, time signature and seed aren't ACE parameters, so a request that
    sets one is refused rather than charged with it quietly dropped (and recorded on the clip as if it were used).
    """
    if mode != "song":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=DURATION_DETAIL)
    if duration is not None and not ace_music_client.DURATION_MIN <= duration <= DURATION_MAX:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=DURATION_DETAIL)
    too_long_caption = len(caption(prompt, style)) > ace_music_client.CAPTION_MAX
    if too_long_caption or len((lyrics or "").strip()) > ace_music_client.LYRICS_MAX:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=LENGTH_DETAIL)
    if not instrumental and not (lyrics or "").strip():
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=LYRICS_NEEDED_DETAIL)
    if (bpm is not None and bpm != "auto") or (key or "").strip() or (time_signature or "").strip() or seed is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=CONTROLS_DETAIL)


async def waiting(settings: ApiSettings) -> int:
    """ACE requests queued or running now."""
    return await Job.find(
        Job.compute_target == COMPUTE_TARGET,
        {"status": {"$in": [JobStatus.QUEUED.value, JobStatus.PROCESSING.value]}},
    ).count()


async def refuse_when_busy(settings: ApiSettings) -> None:
    """503 before the charge when more than ``ace_queue_cap`` ACE requests are already waiting beyond its slots."""
    if await waiting(settings) >= settings.ace_concurrency + settings.ace_queue_cap:
        raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail=BUSY_DETAIL)


def params(job_params: dict) -> dict:
    """ACE's ``params`` object for one song of a job."""
    out: dict = {"model": ACE_MODEL, "caption": caption(job_params.get("prompt", ""), job_params.get("style"))}
    lyrics = (job_params.get("lyrics") or "").strip()
    if lyrics and not job_params.get("instrumental"):
        out["lyrics"] = lyrics
    else:
        out["instrumental"] = True
    if job_params.get("duration") is not None:
        out["duration_sec"] = int(round(float(job_params["duration"])))
    fmt = job_params.get("format") or "wav"
    if fmt in ("wav", "flac"):
        out["formats"] = ["mp3", fmt]  # mp3 is always made; the stored format is asked for too
    return out
