"""DAW-export endpoints (US-14.1), mounted under ``/api/v1/clips``.

* ``POST /clips/{id}/export/daw`` → enqueue a DAW bundle build (202, job id)
* ``GET  /clips/{id}/export/daw`` → download the assembled ZIP (404 until built)

The POST mirrors the editing/extraction async pattern: verify ownership, persist
a queued :class:`~acemusic.api.models.job.Job`, return 202. The build (stems +
MIDI resolution and ZIP assembly) runs in the background worker, which uploads
the bundle to a predictable per-clip key. The GET serves that object directly —
no job id needed — using the same owner-or-public visibility rule as the audio
download. The pack's price is :func:`~acemusic.api.services.credits.daw_pack_cost` (2 credits, less 1 for each of the
song's stems and MIDI already bought), charged when the job is queued and refunded if it fails, like stems and
MIDI. The stems and MIDI it still needs run on the RunPod
worker once both are switched on there, or on this host when it has their libraries.
"""

import asyncio
import logging
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel

from acemusic.daw_export import project_slug
from acemusic.stems_client import STEM_LABELS
from acemusic.storage import get_storage_backend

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
    daw_export as daw_export_service,
    extraction as extraction_service,
    extraction_modes,
)
from ..services.routing import ComputeTarget
from ..services.tiers import Capability
from ..settings import ApiSettings
from ..tasks.daw_export import midi_complete, stem_children
from ._validators import refuse_unless_available

logger = logging.getLogger(__name__)

# Router-level dependency gates every route behind a valid Bearer token
# (mirrors the clips/editing routers), so unauthenticated requests get 401.
router = APIRouter(prefix="/clips", tags=["daw-export"], dependencies=[Depends(get_current_user)])


class DawExportJobResponse(BaseModel):
    """The accepted-job acknowledgement returned with HTTP 202."""

    job_id: str
    status: Literal["queued"] = "queued"


def _daw_target(settings: ApiSettings, *, needs_stems: bool, needs_midi: bool) -> tuple[bool, ComputeTarget | None]:
    """Whether the pack can be built, and where: on the RunPod worker when every part it still needs is switched on
    there (``services/extraction_modes.py``), else here when this host has the libraries for each of them."""
    needed = [
        mode for mode, needs in ((extraction_modes.STEMS, needs_stems), (extraction_modes.MIDI, needs_midi)) if needs
    ]
    if not needed:
        return True, None
    if all(extraction_modes.remote_enabled(settings, mode) for mode in needed):
        return True, ComputeTarget.REMOTE
    # Without settings these ask only whether this host runs them.
    runs_here = {
        extraction_modes.STEMS: availability.stems_available,
        extraction_modes.MIDI: availability.midi_available,
    }
    return all(runs_here[mode]() for mode in needed), None


def _export_path(clip: Clip) -> str:
    """Predictable per-clip storage key the worker writes and the GET serves."""
    return daw_export_service.export_storage_path(clip.user_id, clip.workspace_id, clip.id)


@router.post(
    "/{clip_id}/export/daw",
    response_model=DawExportJobResponse,
    status_code=status.HTTP_202_ACCEPTED,
    # US-26.2: the same capability as POST /studio/export/daw, which builds the same kind
    # of bundle from an arrangement rather than one clip. Gating only that one would have
    # left the per-clip route as the way around it.
    dependencies=[Depends(require_capability(Capability.STUDIO_EDITING))],
)
async def create_daw_export(
    clip_id: str,
    current: CurrentUser = Depends(require_existing_user),
    settings: ApiSettings = Depends(get_settings),
) -> DawExportJobResponse:
    """Enqueue a DAW bundle build for ``clip_id``; poll the job, then GET the ZIP."""
    clip = await clip_service.get_owned_clip(clip_id, current.user_id)
    # The bundle's full_mix (and any on-demand stem/MIDI extraction) round-trips
    # through wav; the server has no ffmpeg to transcode a compressed source, so
    # gate non-wav here with a clear 422 instead of a doomed queued job (mirrors
    # the editing and stems endpoints).
    fmt = clip_service.native_format(clip)
    if fmt != "wav":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"unsupported format {fmt!r} for DAW export; currently only wav is supported.",
        )
    # The build separates stems and transcribes MIDI for whatever isn't already stored, so it needs those to run
    # (here or on the worker) unless the song's stems and MIDI are all there. Refused up front, like the stems and
    # MIDI routes.
    needs_stems = len(await stem_children(clip.id)) < len(STEM_LABELS)
    needs_midi = not midi_complete(clip)
    runnable, target = _daw_target(settings, needs_stems=needs_stems, needs_midi=needs_midi)
    refuse_unless_available(runnable, availability.DAW_EXPORT_COMING_SOON_DETAIL)
    # Charged only once the format and availability checks have passed, so a request that was never going to run
    # costs nothing; a job that fails later is refunded by the worker.
    job = await credits_service.charge_and_create(
        user_id=clip.user_id,
        cost=credits_service.daw_pack_cost(has_stems=not needs_stems, has_midi=not needs_midi),
        action_type=daw_export_service.DAW_EXPORT_JOB_TYPE,
        create=lambda: daw_export_service.create_daw_export_job(
            user_id=clip.user_id,
            workspace_id=clip.workspace_id,
            clip_id=clip.id,
            compute_target=target,
        ),
        # A pack already being built for this song: that job, at no charge. Otherwise two packs queued before either
        # finished would each pay for the same stems and MIDI.
        existing=lambda: extraction_service.find_active_job(daw_export_service.DAW_EXPORT_JOB_TYPE, clip.id),
    )
    return DawExportJobResponse(job_id=str(job.id))


@router.get("/{clip_id}/export/daw")
async def download_daw_export(
    clip_id: str,
    current: CurrentUser = Depends(get_current_user),
) -> Response:
    """Download the owner's assembled DAW bundle ZIP; 404 until it has been built, or to anyone else (#617)."""
    clip = await clip_service.get_owned_clip(clip_id, current.user_id)
    storage = get_storage_backend()
    try:
        data = await asyncio.to_thread(storage.download, _export_path(clip))
    except FileNotFoundError:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="DAW export not found. Trigger it with POST /clips/{id}/export/daw first.",
        )
    filename = f"{project_slug(clip)}_Export.zip"
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
