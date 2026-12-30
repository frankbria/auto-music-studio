"""Clip endpoints (US-9.3 audio retrieval, US-9.4 CRUD), mounted under ``/api/v1/clips``.

* ``GET    /clips``           → paginated list with search/filter/sort (US-9.4)
* ``POST   /clips/upload``    → push a clip in from outside the platform (US-24.5)
* ``GET    /clips/{id}``      → clip metadata (404 if missing/not owned)
* ``PATCH  /clips/{id}``      → rename and/or change visibility (title, visibility; US-17.6, US-20.7)
* ``DELETE /clips/{id}``      → remove the record and its stored audio
* ``GET    /clips/{id}/audio``→ stream audio, byte ranges + ``?format=`` (US-9.3)
* ``GET    /clips/{id}/public``→ metadata for anonymous/non-owner callers (US-20.0)

CRUD is owner-scoped; the audio endpoint honors the three-state ``visibility``
(private/unlisted/public — US-20.7): owner always, non-owner for unlisted/public.
The ``is_public`` field stays a synced denormalization (``visibility == public``)
so ``{"is_public": True}`` queries (public listings) keep excluding unlisted
clips unchanged. The PATCH visibility change is guarded going public — see
:func:`acemusic.api.services.clips.update_clip_fields`.
Note ``GET /clips/{id}`` and ``GET /clips/{id}/public`` are deliberately distinct:
the former 404s on another user's clip even when public, the latter is the
narrower, redacted read that makes link sharing work.
Access and filter rules live in :mod:`acemusic.api.services.clips`.
"""

import asyncio
import logging
import math
from datetime import datetime
from typing import Annotated, Literal

from beanie import PydanticObjectId
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile, status
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from acemusic.storage import StorageBackend, get_storage_backend

from ..auth.dependencies import (
    CurrentUser,
    get_current_user,
    get_current_user_optional,
    require_existing_user,
    require_tier_capability,
)
from ..models import Clip, ReportCategory, User, VisibilityState
from ..services import (
    appeals as appeal_service,
    clips as clip_service,
    engagement as engagement_service,
    reports as report_service,
)
from ..services.audio_conversion import convert_audio_format
from ..services.clips import get_clip_for_streaming
from ..services.tiers import Capability
from ..utils.media_types import get_audio_content_type
from ..utils.range_requests import stream_stored_object
from ..utils.rate_limit import client_key, enforce_discover_rate_limit, enforce_stream_rate_limit

logger = logging.getLogger(__name__)

#: Formats the free tier may not convert to (US-26.2: "MP3 download only").
LOSSLESS_FORMATS = frozenset({"wav", "flac"})


async def _download_clip_audio(storage: StorageBackend, clip: Clip) -> bytes:
    """Download a clip's stored audio, mapping a missing object to a 404.

    The document exists but its object is gone — a data-integrity problem worth
    logging, surfaced to the client as a plain 404. Storage I/O is synchronous,
    so keep it off the event loop.
    """
    try:
        return await asyncio.to_thread(storage.download, clip.file_path)
    except FileNotFoundError:
        logger.warning("Clip %s exists but its audio object %r is missing", clip.id, clip.file_path)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio file not found.")


async def _clip_audio_size(storage: StorageBackend, clip: Clip) -> int:
    """Return a clip audio object's byte length, mapping a missing object to 404."""
    try:
        return await asyncio.to_thread(storage.size, clip.file_path)
    except FileNotFoundError:
        logger.warning("Clip %s exists but its audio object %r is missing", clip.id, clip.file_path)
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Audio file not found.")


# Titles are stored verbatim and re-served on every list; cap them so one PATCH
# cannot bloat the document (mirrors the users router's field caps).
CLIP_TITLE_MAX_LENGTH = 200
PER_PAGE_DEFAULT = 20
PER_PAGE_MAX = 100

# Router-level dependency gates every route behind a valid Bearer token
# (mirrors the jobs/generation routers), so unauthenticated requests get 401.
router = APIRouter(prefix="/clips", tags=["clips"], dependencies=[Depends(get_current_user)])

# Public-facing clip reads live here: they must serve *public* clips to
# anonymous callers (US-14.2 audio streaming, US-20.0 metadata), so this router
# omits the blanket auth gate above. Auth is still resolved per-request
# (get_current_user_optional) to enforce private-clip access, and every route
# here MUST resolve visibility through a get_clip_for_streaming-style helper
# rather than trusting the caller. Mounted alongside ``router`` in main.py.
stream_router = APIRouter(prefix="/clips", tags=["clips"])


class ClipSearchParams(BaseModel):
    """Query parameters for ``GET /clips`` (validated as one unit via Depends)."""

    workspace_id: str | None = None
    search: str | None = None
    style: str | None = None
    bpm_min: int | None = Field(default=None, ge=0)
    bpm_max: int | None = Field(default=None, ge=0)
    key: str | None = None
    model: str | None = None
    sort: Literal["newest", "oldest"] = "newest"
    page: int = Field(default=1, ge=1)
    per_page: int = Field(default=PER_PAGE_DEFAULT, ge=1, le=PER_PAGE_MAX)

    @field_validator("search", "style")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        # `?search=` must mean "no filter"; an empty needle would otherwise
        # become an empty regex that matches every clip with the field set.
        if value is None:
            return None
        return value.strip() or None

    @model_validator(mode="after")
    def _check_bpm_range(self) -> "ClipSearchParams":
        # An inverted range can never match; reject it as the client error it
        # is instead of silently returning an empty page.
        if self.bpm_min is not None and self.bpm_max is not None and self.bpm_min > self.bpm_max:
            raise ValueError("bpm_min must not be greater than bpm_max.")
        return self


class ClipUpdate(BaseModel):
    """Clip edit payload. ``extra="forbid"`` rejects any field other than the
    client-writable ones (title, is_public, visibility) with 422. All are
    optional; an omitted field is left unchanged."""

    model_config = ConfigDict(extra="forbid")

    title: Annotated[str, Field(min_length=1, max_length=CLIP_TITLE_MAX_LENGTH)] | None = None
    # US-17.6 publish toggle, kept for back-compat. Superseded by `visibility`
    # (US-20.7); going public via either field is guarded (title + style tags)
    # in the service, unpublishing is always allowed.
    is_public: bool | None = None
    # US-20.7 three-state visibility. Takes precedence over is_public when both
    # are supplied in the same request (see update_clip_fields).
    visibility: VisibilityState | None = None

    @field_validator("title")
    @classmethod
    def _check_title(cls, value: str | None) -> str | None:
        if value is None:
            return value
        value = value.strip()
        if not value:
            raise ValueError("Clip title must not be blank.")
        return value

    @model_validator(mode="after")
    def _reject_explicit_null(self) -> "ClipUpdate":
        # An omitted field is a no-op; an explicit null is a malformed request
        # (neither field has a "cleared" state) and must not masquerade as success.
        if "title" in self.model_fields_set and self.title is None:
            raise ValueError("title must be a non-empty string; omit the field to leave it unchanged.")
        if "visibility" in self.model_fields_set and self.visibility is None:
            raise ValueError("visibility must be one of private/unlisted/public; omit the field to leave it unchanged.")
        return self


class ClipResponse(BaseModel):
    # ``file_path`` is deliberately absent: storage keys are internal, and
    # clients retrieve audio through ``GET /clips/{id}/audio``.
    id: str
    workspace_id: str
    title: str | None
    format: str | None
    duration: float | None
    bpm: int | None
    key: str | None
    style_tags: list[str]
    lyrics: str | None
    vocal_language: str | None
    model: str | None
    seed: int | None
    inference_steps: int | None
    parent_clip_ids: list[str]
    generation_mode: str | None
    is_public: bool
    visibility: VisibilityState
    content_warning: bool
    flagged_at: datetime | None
    removed_at: datetime | None
    created_at: datetime
    # #735: the owner's public name (display name, else handle); null when they set neither.
    artist: str | None = None

    @classmethod
    def from_clip(cls, clip: Clip, artist: str | None = None) -> "ClipResponse":
        return cls(
            id=str(clip.id),
            workspace_id=str(clip.workspace_id),
            title=clip.title,
            format=clip.format,
            duration=clip.duration,
            bpm=clip.bpm,
            key=clip.key,
            style_tags=clip.style_tags,
            lyrics=clip.lyrics,
            vocal_language=clip.vocal_language,
            model=clip.model,
            seed=clip.seed,
            inference_steps=clip.inference_steps,
            parent_clip_ids=[str(pid) for pid in clip.parent_clip_ids],
            generation_mode=clip.generation_mode,
            is_public=clip.is_public,
            visibility=clip.visibility,
            content_warning=clip.content_warning,
            flagged_at=clip.flagged_at,
            removed_at=clip.removed_at,
            created_at=clip.created_at,
            artist=artist,
        )


async def artist_names(clips: list[Clip]) -> dict[PydanticObjectId, str | None]:
    """Each owner's public name (#735), in one query per page rather than one per clip."""
    owners = await User.find({"_id": {"$in": list({clip.user_id for clip in clips})}}).to_list()
    # Stripped: profile updates accept a whitespace-only display name.
    return {owner.id: (owner.display_name or "").strip() or owner.handle for owner in owners}


async def clip_responses(clips: list[Clip]) -> list[ClipResponse]:
    names = await artist_names(clips)
    return [ClipResponse.from_clip(clip, names.get(clip.user_id)) for clip in clips]


class PublicClipResponse(ClipResponse):
    """A clip as served by the anonymous public read (US-20.0).

    Extends :class:`ClipResponse` with ``is_owner`` — computed server-side, so
    the owner's id never reaches the wire — and blanks the fields a stranger has
    no business seeing:

    * ``workspace_id`` and ``parent_clip_ids`` — internal ids that correlate a
      user's clips to each other. An ancestor is often *private*, and an
      ObjectId embeds its creation time, so echoing ancestry would reveal that a
      private clip exists and roughly when it was made. :func:`get_lineage`
      already refuses to leak ancestors across users; this keeps the metadata
      read consistent with that.
    * ``seed``/``inference_steps`` — the generation recipe.

    Nothing a visitor sees on the public song page renders any of them (the
    lineage panel is an owner-scoped, authenticated read), while the owner still
    needs them for the remix and lineage flows, so their own read keeps all four.
    Widening this response widens what the whole internet can read.
    """

    # Widened from ClipResponse's ``str``: null for a non-owner, set for the owner.
    workspace_id: str | None
    is_owner: bool
    # #656: public counts. Shares are counted too, but only admins see them.
    play_count: int = 0
    like_count: int = 0
    viewer_liked: bool = False
    # #802: the prompt an admin published with a staff pick, for the landing page.
    staff_pick_prompt: str | None = None

    @classmethod
    def from_clip_for(
        cls, clip: Clip, current_user_id: str | None, liked: bool = False, artist: str | None = None
    ) -> "PublicClipResponse":
        is_owner = current_user_id is not None and str(clip.user_id) == current_user_id
        fields = ClipResponse.from_clip(clip, artist).model_dump()
        if not is_owner:
            fields.update(workspace_id=None, seed=None, inference_steps=None, parent_clip_ids=[])
        return cls(
            **fields,
            is_owner=is_owner,
            play_count=clip.play_count,
            like_count=clip.like_count,
            viewer_liked=liked,
            staff_pick_prompt=clip.staff_pick_prompt,
        )


async def public_clip_responses(clips: list[Clip], current_user_id: str | None) -> list[PublicClipResponse]:
    """A page of public cards for this viewer, each marked with whether they liked it (#656)."""
    liked = await engagement_service.liked_clip_ids(current_user_id, [clip.id for clip in clips])
    names = await artist_names(clips)
    return [
        PublicClipResponse.from_clip_for(clip, current_user_id, str(clip.id) in liked, names.get(clip.user_id))
        for clip in clips
    ]


class FullSongStepsRequest(BaseModel):
    """The sections a finished Get Full Song build made, to fold under its song."""

    model_config = ConfigDict(extra="forbid")

    seed_id: str
    clip_ids: Annotated[list[str], Field(min_length=1, max_length=clip_service.MAX_FULL_SONG_STEP_IDS)]


class FullSongStepsResponse(BaseModel):
    clip_id: str
    folded: int


class ClipListResponse(BaseModel):
    clips: list[ClipResponse]
    total: int
    page: int
    per_page: int
    total_pages: int


class ClipSummary(BaseModel):
    """A node in a lineage/children response: enough to identify a clip and how
    it was made, without the full metadata payload of ``ClipResponse``."""

    id: str
    title: str | None
    generation_mode: str | None
    parent_clip_ids: list[str]
    created_at: datetime

    @classmethod
    def from_clip(cls, clip: Clip) -> "ClipSummary":
        return cls(
            id=str(clip.id),
            title=clip.title,
            generation_mode=clip.generation_mode,
            parent_clip_ids=[str(pid) for pid in clip.parent_clip_ids],
            created_at=clip.created_at,
        )


class LineageNode(ClipSummary):
    """A lineage node: a clip summary plus its distance from the queried clip."""

    # 0 is the queried clip; 1 its parents; 2 their parents; … (US-10.6).
    depth: int

    @classmethod
    def from_clip(cls, clip: Clip, depth: int) -> "LineageNode":
        return cls(**ClipSummary.from_clip(clip).model_dump(), depth=depth)


class ClipLineageResponse(BaseModel):
    """A clip's ancestry tree (US-10.6): the clip at depth 0 and its ancestors."""

    clip_id: str
    # The depth cap that was applied (always ``MAX_LINEAGE_DEPTH``), not the
    # deepest node returned — read ``nodes[*].depth`` for that.
    depth_limit: int
    # True when ancestors remain beyond ``depth_limit`` (the tree was capped).
    # Ownership-filtered ancestors are excluded silently, not reflected here.
    depth_truncated: bool
    nodes: list[LineageNode]


class ClipChildrenResponse(BaseModel):
    """The clips directly derived from a clip (US-10.6)."""

    clip_id: str
    total: int
    children: list[ClipSummary]


class SimilarClipsResponse(BaseModel):
    """Clips similar to a seed clip (US-14.4), ranked most-similar first.

    ``total`` is the number of candidates that matched before ``limit`` was
    applied, so a client can tell a truncated radio queue from an exhausted one.
    Candidates include other users' public clips, so each is served as a
    :class:`PublicClipResponse` (``is_owner``, recipe blanked for non-owners).
    """

    clips: list[PublicClipResponse]
    total: int
    limit: int


@router.get("", response_model=ClipListResponse)
async def list_clips(
    # Annotated[..., Query()] (not plain Depends) makes FastAPI validate the
    # model as one unit, so the cross-field bpm validator surfaces as 422.
    params: Annotated[ClipSearchParams, Query()],
    current: CurrentUser = Depends(require_existing_user),
) -> ClipListResponse:
    items, total = await clip_service.list_clips(
        current.user_id,
        workspace_id=params.workspace_id,
        search=params.search,
        style=params.style,
        bpm_min=params.bpm_min,
        bpm_max=params.bpm_max,
        key=params.key,
        model=params.model,
        sort=params.sort,
        page=params.page,
        per_page=params.per_page,
    )
    return ClipListResponse(
        clips=await clip_responses(items),
        total=total,
        page=params.page,
        per_page=params.per_page,
        total_pages=math.ceil(total / params.per_page),
    )


@router.post("/upload", response_model=ClipResponse, status_code=status.HTTP_201_CREATED)
async def upload_clip(
    file: UploadFile = File(...),
    workspace_id: str = Form(...),
    title: str | None = Form(default=None),
    duration: float | None = Form(default=None),
    bpm: int | None = Form(default=None),
    key: str | None = Form(default=None),
    style_tags: str | None = Form(default=None),
    model: str | None = Form(default=None),
    current: CurrentUser = Depends(require_existing_user),
) -> ClipResponse:
    """Store an audio file produced outside the platform as a clip (US-24.5).

    Used by the VST3 plugin to push a locally generated clip back to the musician's
    workspace. The format is sniffed from the bytes, not taken from the filename or the
    declared content type.
    """
    # Rejected before the body is buffered when the client reports a size, with the
    # actual byte length re-checked in the service as the authority — the same two-step
    # the artwork upload uses.
    if file.size is not None and file.size > clip_service.CLIP_UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Audio exceeds the maximum upload size of {clip_service.CLIP_UPLOAD_MAX_BYTES} bytes.",
        )

    data = await file.read()
    tags = [tag.strip() for tag in (style_tags or "").split(",") if tag.strip()]

    clip = await clip_service.upload_clip(
        current.user_id,
        workspace_id,
        data,
        title=title,
        duration=duration,
        bpm=bpm,
        key=key,
        style_tags=tags,
        model=model,
    )
    [response] = await clip_responses([clip])
    return response


@router.get("/{clip_id}", response_model=ClipResponse)
async def get_clip(clip_id: str, current: CurrentUser = Depends(require_existing_user)) -> ClipResponse:
    clip = await clip_service.get_owned_clip(clip_id, current.user_id)
    [response] = await clip_responses([clip])
    return response


@router.get("/{clip_id}/lineage", response_model=ClipLineageResponse)
async def get_clip_lineage(clip_id: str, current: CurrentUser = Depends(require_existing_user)) -> ClipLineageResponse:
    """Return the clip's full ancestry tree — parents, grandparents, … up to the
    original generation (US-10.6), capped at ``MAX_LINEAGE_DEPTH`` levels."""
    nodes, truncated = await clip_service.get_lineage(clip_id, current.user_id)
    # nodes[0] is always the subject clip (depth 0); echo its normalized id so the
    # response matches the children endpoint regardless of the path's id casing.
    subject, _ = nodes[0]
    return ClipLineageResponse(
        clip_id=str(subject.id),
        depth_limit=clip_service.MAX_LINEAGE_DEPTH,
        depth_truncated=truncated,
        nodes=[LineageNode.from_clip(clip, depth) for clip, depth in nodes],
    )


@router.get("/{clip_id}/similar", response_model=SimilarClipsResponse)
async def get_similar_clips(
    clip_id: str,
    scope: Literal["mine", "public", "all"] = "all",
    limit: int = Query(default=20, ge=1, le=50),
    current: CurrentUser = Depends(require_existing_user),
) -> SimilarClipsResponse:
    """Return clips similar to this one for radio-style discovery (US-14.4).

    Similarity blends shared style tags, BPM proximity, related key, and matching
    model/generation-mode. ``scope`` selects the candidate pool: the caller's own
    clips, public clips, or both (default). 404 if the seed is unknown, 403 if it
    is another user's private clip, 200 with an empty list if nothing matches.
    """
    clips, total = await clip_service.find_similar_clips(clip_id, current.user_id, scope, limit)
    return SimilarClipsResponse(
        clips=await public_clip_responses(clips, current.user_id),
        total=total,
        limit=limit,
    )


class ClipReportRequest(BaseModel):
    category: ReportCategory
    details: str | None = Field(default=None, max_length=1000)

    @field_validator("details")
    @classmethod
    def _strip(cls, value: str | None) -> str | None:
        return (value or "").strip() or None


class ClipReportResponse(BaseModel):
    detail: str


@router.post("/{clip_id}/report", response_model=ClipReportResponse, status_code=status.HTTP_201_CREATED)
async def report_clip(
    clip_id: str, body: ClipReportRequest, request: Request, current: CurrentUser = Depends(require_existing_user)
) -> ClipReportResponse:
    """Report a clip for moderation review (US-27.2). 409 if this user already reported it.

    429 past the per-user hourly limit (#534). Every attempt that reaches the handler
    counts, 404/403/400/409 included, so scripting reports against guessed clip IDs is
    capped as well. A malformed body is a 422 before this runs and costs nothing.
    """
    request.app.state.report_limiter.check(current.user_id)
    await report_service.report_clip(clip_id, current.user_id, body.category, body.details)
    return ClipReportResponse(detail="Report received. Our team will review it.")


class ClipAppealRequest(BaseModel):
    reason: str = Field(max_length=2000)
    context: str | None = Field(default=None, max_length=2000)

    @field_validator("reason")
    @classmethod
    def _require_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Tell us why the decision should be reviewed.")
        return value.strip()

    @field_validator("context")
    @classmethod
    def _strip_context(cls, value: str | None) -> str | None:
        return (value or "").strip() or None


class ClipAppealInfoRequest(BaseModel):
    context: str = Field(max_length=2000)

    @field_validator("context")
    @classmethod
    def _require_context(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Add the information the moderator asked for.")
        return value.strip()


@router.post("/{clip_id}/appeal", response_model=appeal_service.AppealView, status_code=status.HTTP_201_CREATED)
async def appeal_clip(
    clip_id: str, body: ClipAppealRequest, current: CurrentUser = Depends(require_existing_user)
) -> appeal_service.AppealView:
    """Appeal the moderation decision on your own clip (US-27.4). 409 if this decision was already appealed."""
    appeal = await appeal_service.submit_appeal(clip_id, current.user_id, body.reason, body.context)
    return appeal_service.AppealView.of(appeal)


@router.patch("/{clip_id}/appeal", response_model=appeal_service.AppealView)
async def answer_appeal_info_request(
    clip_id: str, body: ClipAppealInfoRequest, current: CurrentUser = Depends(require_existing_user)
) -> appeal_service.AppealView:
    """Send the information an admin asked for and put the appeal back in the queue (US-27.4)."""
    appeal = await appeal_service.answer_info_request(clip_id, current.user_id, body.context)
    return appeal_service.AppealView.of(appeal)


@router.get("/{clip_id}/children", response_model=ClipChildrenResponse)
async def get_clip_children(
    clip_id: str, current: CurrentUser = Depends(require_existing_user)
) -> ClipChildrenResponse:
    """Return the clips directly derived from this clip (US-10.6)."""
    clip, children = await clip_service.get_children(clip_id, current.user_id)
    return ClipChildrenResponse(
        clip_id=str(clip.id),
        total=len(children),
        children=[ClipSummary.from_clip(child) for child in children],
    )


@router.post("/{clip_id}/full-song-steps", response_model=FullSongStepsResponse)
async def fold_full_song_steps(
    clip_id: str, body: FullSongStepsRequest, current: CurrentUser = Depends(require_existing_user)
) -> FullSongStepsResponse:
    """Fold a finished full song's section clips under it, so the Library lists one song."""
    folded = await clip_service.fold_full_song_steps(
        clip_id, current.user_id, seed_id=body.seed_id, step_ids=body.clip_ids
    )
    return FullSongStepsResponse(clip_id=clip_id, folded=folded)


@router.patch("/{clip_id}", response_model=ClipResponse)
async def update_clip(
    clip_id: str,
    body: ClipUpdate,
    current: CurrentUser = Depends(require_existing_user),
) -> ClipResponse:
    """Rename and/or change visibility; an empty body is a no-op returning the
    current state. Going public without a title or style tags is rejected 422."""
    clip = await clip_service.update_clip_fields(
        clip_id, current.user_id, title=body.title, is_public=body.is_public, visibility=body.visibility
    )
    [response] = await clip_responses([clip])
    return response


@router.delete("/{clip_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_clip(clip_id: str, current: CurrentUser = Depends(require_existing_user)) -> Response:
    await clip_service.delete_clip(clip_id, current.user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{clip_id}/audio")
async def get_clip_audio(
    clip_id: str,
    request: Request,
    format: Literal["wav", "flac", "mp3"] | None = Query(
        default=None,
        description="Convert to this format on the fly (default: the clip's stored format).",
    ),
    current: CurrentUser = Depends(get_current_user),
) -> Response:
    """The owner's clip audio, full (200) or a byte range (206). Visitors stream instead (#617)."""
    clip = await clip_service.get_owned_clip(clip_id, current.user_id)

    # US-26.2: the free tier is "MP3 download only". Gated on the requested format rather
    # than the endpoint, so ordinary playback of a clip in its stored format is untouched
    # — this only refuses an explicit *conversion* to a lossless one.
    if format in LOSSLESS_FORMATS and format != clip_service.native_format(clip):
        await require_tier_capability(current.user_id, Capability.LOSSLESS_EXPORT)

    storage = get_storage_backend()
    native_format = clip_service.native_format(clip)

    # Conversion needs the whole object (a re-encode has a different byte layout),
    # so Range doesn't apply — download, convert, and serve buffered.
    if format is not None and format != native_format:
        audio = await _download_clip_audio(storage, clip)
        try:
            audio = await asyncio.to_thread(convert_audio_format, audio, native_format, format)
        except Exception as exc:
            logger.exception("Format conversion of clip %s (%s -> %s) failed", clip.id, native_format, format)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Could not convert audio to {format}.",
            ) from exc
        return Response(content=audio, media_type=get_audio_content_type(format))

    # Unconverted: stream the stored representation with Range support so a large
    # object is never buffered whole.
    total = await _clip_audio_size(storage, clip)
    return await stream_stored_object(
        storage,
        clip.file_path,
        total,
        get_audio_content_type(native_format),
        {"Accept-Ranges": "bytes"},
        request.headers.get("range"),
    )


@stream_router.get(
    "/{clip_id}/public",
    response_model=PublicClipResponse,
    dependencies=[Depends(enforce_stream_rate_limit)],
)
async def get_clip_public(
    clip_id: str,
    current: CurrentUser | None = Depends(get_current_user_optional),
) -> PublicClipResponse:
    """Read a public clip's metadata without authentication (US-20.0).

    The read side of link sharing: ``{origin}/song/{id}`` has to open for a
    signed-out recipient. Visibility follows the streaming rules exactly
    (:func:`get_clip_for_streaming`, US-14.2) — anonymous callers see public
    clips and get an indistinguishable 404 for private-or-unknown ones, while
    authenticated callers get 403 on another user's private clip.

    Deliberately *not* the owner-scoped CRUD ``GET /clips/{id}``, which still
    404s on another user's clip even when it is public. This is a separate,
    narrower path: see :class:`PublicClipResponse` for what a stranger may read.
    """
    clip = await get_clip_for_streaming(clip_id, current.user_id if current else None)
    [response] = await public_clip_responses([clip], current.user_id if current else None)
    return response


def _listener(request: Request, current: CurrentUser | None) -> str:
    """Who a play or share is counted for: the user, or a signed-out listener's address (#656)."""
    return current.user_id if current else f"ip:{client_key(request, request.app.state.settings.trusted_proxy_set)}"


@stream_router.post(
    "/{clip_id}/play", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(enforce_discover_rate_limit)]
)
async def record_play(
    clip_id: str, request: Request, current: CurrentUser | None = Depends(get_current_user_optional)
) -> Response:
    """Count a play of a public clip; the player reports it after 30 s of listening. Once per listener per hour."""
    await engagement_service.record_play(clip_id, _listener(request, current))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@stream_router.post(
    "/{clip_id}/share", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(enforce_discover_rate_limit)]
)
async def record_share(
    clip_id: str, request: Request, current: CurrentUser | None = Depends(get_current_user_optional)
) -> Response:
    """Count a Share click or link copy of a public clip. Once per user per day."""
    await engagement_service.record_share(clip_id, _listener(request, current))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


class LikeResponse(BaseModel):
    liked: bool
    like_count: int


@router.put("/{clip_id}/like", response_model=LikeResponse)
async def like_clip(clip_id: str, current: CurrentUser = Depends(require_existing_user)) -> LikeResponse:
    """Like a public clip (#656). Liking it again changes nothing."""
    return LikeResponse(liked=True, like_count=await engagement_service.set_like(clip_id, current.user_id, True))


@router.delete("/{clip_id}/like", response_model=LikeResponse)
async def unlike_clip(clip_id: str, current: CurrentUser = Depends(require_existing_user)) -> LikeResponse:
    """Undo a like (#656). Undoing one that isn't there changes nothing."""
    return LikeResponse(liked=False, like_count=await engagement_service.set_like(clip_id, current.user_id, False))


@stream_router.get("/{clip_id}/stream", dependencies=[Depends(enforce_stream_rate_limit)])
async def stream_clip_audio(
    clip_id: str,
    request: Request,
    format: Literal["wav", "mp3"] | None = Query(
        default=None,
        description="Convert to this format on the fly (mp3 for size, wav for lossless; default: stored format).",
    ),
    current: CurrentUser | None = Depends(get_current_user_optional),
) -> Response:
    """Stream a clip's audio with seeking support (US-14.2).

    Public clips stream without authentication; private clips require the owner.
    Honors single- and multi-range requests (206 / ``multipart/byteranges``),
    serves the full body otherwise (200), and rate-limits per client IP.
    """
    clip = await get_clip_for_streaming(clip_id, current.user_id if current else None)

    storage = get_storage_backend()
    native_format = clip_service.native_format(clip)

    # US-26.2: the same lossless gate as GET /clips/{id}/audio. This endpoint offers the
    # identical on-the-fly conversion, so without it "download the WAV" is one URL away
    # from the refusal the sibling endpoint just made — and the anonymous path means
    # signing out would work too, hence the gate covers callers with no account.
    if format in LOSSLESS_FORMATS and format != native_format:
        await require_tier_capability(current.user_id if current else None, Capability.LOSSLESS_EXPORT)
    cache_control = clip_service.media_cache_control(clip)

    # Conversion needs the whole object and produces a different byte layout, so
    # Range (and Accept-Ranges) doesn't apply — download, convert, serve buffered.
    if format is not None and format != native_format:
        audio = await _download_clip_audio(storage, clip)
        try:
            audio = await asyncio.to_thread(convert_audio_format, audio, native_format, format)
        except Exception as exc:
            logger.exception("Format conversion of clip %s (%s -> %s) failed", clip.id, native_format, format)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Could not convert audio to {format}.",
            ) from exc
        return Response(
            content=audio, media_type=get_audio_content_type(format), headers={"Cache-Control": cache_control}
        )

    # Unconverted: stream the stored representation with Range support.
    total = await _clip_audio_size(storage, clip)
    return await stream_stored_object(
        storage,
        clip.file_path,
        total,
        get_audio_content_type(native_format),
        {"Accept-Ranges": "bytes", "Cache-Control": cache_control},
        request.headers.get("range"),
    )
