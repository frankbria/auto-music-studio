"""Stem / MIDI extraction endpoints (US-10.2), mounted under ``/api/v1/clips``.

* ``POST /clips/{id}/stems`` → separate into vocals/drums/bass/other (4 child clips)
* ``GET  /clips/{id}/stems`` → the stem clip ids if separation has been done
* ``POST /clips/{id}/midi``  → extract melody/chords/drums/bass MIDI files
* ``GET  /clips/{id}/midi``  → download URLs for extracted MIDI files

The POST endpoints are *cache-first*: if a clip already has stems (child clips)
or MIDI (``Clip.midi_paths``), they return the existing results with 200 instead
of enqueuing a duplicate job. Otherwise they persist a queued
:class:`~acemusic.api.models.job.Job` and return 202 with a job id trackable via
``GET /api/v1/jobs/{id}/status`` (mirrors the editing endpoints).

Stems and MIDI run on this host when their libraries are installed, or on the
RunPod worker once switched on (``services/extraction_modes.py``); off, they are
refused before charging. US-26.1 prices them: stems and MIDI each cost 1 credit. The cache-first behaviour above is what
keeps that fair — re-requesting stems a clip already has returns them with 200 and
charges nothing, so the credit buys the separation, not the lookup.
"""

import logging

from beanie.operators import In
from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel

from acemusic.stems_client import STEM_LABELS

from ..auth.dependencies import (
    CurrentUser,
    get_current_user,
    get_settings,
    require_capability,
    require_existing_user,
)
from ..models import Clip
from ..services import (
    availability,
    clips as clip_service,
    credits as credits_service,
    extraction as extraction_service,
    extraction_modes,
)
from ..services.audio_conversion import CONVERSION_FORMATS
from ..services.routing import ComputeTarget
from ..services.tiers import Capability
from ..settings import ApiSettings
from ._validators import refuse_unless_available

logger = logging.getLogger(__name__)

# A cached stem set counts as complete only when every label is present; if the
# owner deleted one of the child clips, re-POSTing must re-run separation rather
# than return a partial result.
_EXPECTED_STEM_LABELS = frozenset(STEM_LABELS)

# Router-level dependency gates every route behind a valid Bearer token (mirrors
# the clips/editing routers), so unauthenticated requests get 401.
router = APIRouter(prefix="/clips", tags=["extraction"], dependencies=[Depends(get_current_user)])


def _unprocessable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail)


def _require_wav(clip: Clip) -> None:
    """422 unless the clip's audio is wav.

    Stem separation and MIDI extraction read the source through torchaudio /
    basic-pitch, which need ffmpeg for compressed formats (absent on the
    server). Gate at request time so a bad job fails fast with a clear message
    instead of an opaque worker error (mirrors the editing endpoints).
    """
    fmt = clip_service.native_format(clip)
    if fmt != "wav":
        raise _unprocessable(f"unsupported format {fmt!r} for extraction; currently only wav is supported.")


STEMS_FORMAT_DETAIL = "Stems can be made from WAV, MP3 or FLAC songs only. You haven't been charged."


def _require_stems_format(clip: Clip) -> None:
    """422 unless the clip's audio is one the stems job can convert to wav (``audio_conversion``)."""
    if clip_service.native_format(clip) not in CONVERSION_FORMATS:
        raise _unprocessable(STEMS_FORMAT_DETAIL)


def _target(settings: ApiSettings, mode: str) -> ComputeTarget | None:
    """``REMOTE`` when ``mode`` is switched on for the RunPod worker, else ``None`` (this host runs it)."""
    return ComputeTarget.REMOTE if extraction_modes.remote_enabled(settings, mode) else None


class ExtractionJobResponse(BaseModel):
    """The accepted-job acknowledgement returned with HTTP 202."""

    job_id: str
    status: str = "queued"


class StemsResult(BaseModel):
    """Existing stems for a clip (returned by GET, and by POST on a cache hit)."""

    stem_clip_ids: list[str]
    labels: list[str]
    parent_clip_id: str


class MidiResult(BaseModel):
    """Extracted MIDI for a clip (returned by GET, and by POST on a cache hit)."""

    download_urls: dict[str, str]
    parent_clip_id: str


async def _existing_stems(clip: Clip) -> list[Clip]:
    """Child clips produced by a prior stem-separation of ``clip`` (label-ordered)."""
    stems = await Clip.find(
        In(Clip.parent_clip_ids, [clip.id]),
        Clip.generation_mode == extraction_service.STEMS_JOB_TYPE,
    ).to_list()
    # Stable, predictable order regardless of insertion/scan order.
    return sorted(stems, key=lambda c: extraction_service.stem_label(c) or "")


def _stems_result(parent: Clip, stems: list[Clip]) -> StemsResult:
    return StemsResult(
        stem_clip_ids=[str(c.id) for c in stems],
        labels=[extraction_service.stem_label(c) or "" for c in stems],
        parent_clip_id=str(parent.id),
    )


async def _midi_result(clip: Clip) -> MidiResult:
    """Resolve the clip's stored MIDI keys to retrievable URLs at read time."""
    urls = await extraction_service.resolve_midi_urls(clip.midi_paths or {})
    return MidiResult(download_urls=urls, parent_clip_id=str(clip.id))


@router.post(
    "/{clip_id}/stems",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=None,
    # US-26.2: Pro-only. The dependency runs before the handler, so a free account is
    # refused before a clip is even looked up.
    dependencies=[Depends(require_capability(Capability.STEMS))],
)
async def separate_stems(
    clip_id: str,
    response: Response,
    current: CurrentUser = Depends(require_existing_user),
    settings: ApiSettings = Depends(get_settings),
) -> ExtractionJobResponse | StemsResult:
    """Enqueue stem separation of ``clip_id`` (or return cached stems with 200)."""
    clip = await clip_service.get_owned_clip(clip_id, current.user_id)

    existing = await _existing_stems(clip)
    if _EXPECTED_STEM_LABELS.issubset({extraction_service.stem_label(c) for c in existing}):
        response.status_code = status.HTTP_200_OK
        return _stems_result(clip, existing)

    _require_stems_format(clip)
    refuse_unless_available(availability.stems_available(settings), availability.STEMS_COMING_SOON_DETAIL)
    # Charged only once the cache miss and the format check have passed, so a
    # request that was never going to run costs nothing (US-26.1).
    job = await credits_service.charge_and_create(
        user_id=clip.user_id,
        cost=credits_service.STEMS_COST,
        action_type=extraction_service.STEMS_JOB_TYPE,
        create=lambda: extraction_service.create_extraction_job(
            user_id=clip.user_id,
            workspace_id=clip.workspace_id,
            job_type=extraction_service.STEMS_JOB_TYPE,
            clip_id=clip.id,
            compute_target=_target(settings, extraction_modes.STEMS),
        ),
        # Stems already being made for this song: that job, at no charge.
        existing=lambda: extraction_service.find_active_job(extraction_service.STEMS_JOB_TYPE, clip.id),
    )
    return ExtractionJobResponse(job_id=str(job.id))


@router.get("/{clip_id}/stems", response_model=StemsResult)
async def get_stems(
    clip_id: str,
    current: CurrentUser = Depends(require_existing_user),
) -> StemsResult:
    """Return the stem clip ids for ``clip_id`` (404 until the full set exists).

    A partial set (the owner deleted one of the child stem clips) is treated as
    "not separated", matching the POST cache check — the endpoint never reports a
    separation that is missing required labels.
    """
    clip = await clip_service.get_owned_clip(clip_id, current.user_id)
    existing = await _existing_stems(clip)
    if not _EXPECTED_STEM_LABELS.issubset({extraction_service.stem_label(c) for c in existing}):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No stems for this clip.")
    return _stems_result(clip, existing)


@router.post(
    "/{clip_id}/midi",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=None,
    dependencies=[Depends(require_capability(Capability.MIDI))],
)
async def extract_midi(
    clip_id: str,
    response: Response,
    current: CurrentUser = Depends(require_existing_user),
    settings: ApiSettings = Depends(get_settings),
) -> ExtractionJobResponse | MidiResult:
    """Enqueue MIDI extraction of ``clip_id`` (or return cached MIDI with 200)."""
    clip = await clip_service.get_owned_clip(clip_id, current.user_id)

    if clip.midi_paths:
        response.status_code = status.HTTP_200_OK
        return await _midi_result(clip)

    _require_wav(clip)
    refuse_unless_available(availability.midi_available(settings), availability.MIDI_COMING_SOON_DETAIL)
    job = await credits_service.charge_and_create(
        user_id=clip.user_id,
        cost=credits_service.MIDI_COST,
        action_type=extraction_service.MIDI_JOB_TYPE,
        create=lambda: extraction_service.create_extraction_job(
            user_id=clip.user_id,
            workspace_id=clip.workspace_id,
            job_type=extraction_service.MIDI_JOB_TYPE,
            clip_id=clip.id,
            compute_target=_target(settings, extraction_modes.MIDI),
        ),
        existing=lambda: extraction_service.find_active_job(extraction_service.MIDI_JOB_TYPE, clip.id),
    )
    return ExtractionJobResponse(job_id=str(job.id))


@router.get("/{clip_id}/midi", response_model=MidiResult)
async def get_midi(
    clip_id: str,
    current: CurrentUser = Depends(require_existing_user),
) -> MidiResult:
    """Return download URLs for ``clip_id``'s MIDI files (404 if not yet extracted)."""
    clip = await clip_service.get_owned_clip(clip_id, current.user_id)
    if not clip.midi_paths:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No MIDI for this clip.")
    return await _midi_result(clip)
