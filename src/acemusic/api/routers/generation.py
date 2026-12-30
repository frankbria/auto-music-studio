"""Generation endpoint (US-9.1), mounted under ``/api/v1/generate``.

``POST /api/v1/generate`` accepts the full creative parameter set — text-to-music
("song") and "sound" (one-shot / loop) modes — validates it, creates a queued
:class:`~acemusic.api.models.job.Job`, and returns a job id for async tracking.
Actual job execution is US-9.2; this endpoint only validates and enqueues.

Request/response schemas live here, matching the auth and users routers. Field
bounds and enumerations come from :mod:`acemusic.constants` so CLI and API
validation share one source of truth.
"""

import logging
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from acemusic.constants import (
    BPM_MAX,
    BPM_MIN,
    DURATION_MAX,
    DURATION_MIN,
    INFERENCE_STEPS_MAX,
    KEY_MAX_LENGTH,
    LYRICS_MAX_LENGTH,
    PROMPT_MAX_LENGTH,
    SEED_MAX,
    SEED_MIN,
    STYLE_INFLUENCE_MAX,
    STYLE_INFLUENCE_MIN,
    STYLE_MAX_LENGTH,
    VOCAL_LANGUAGE_MAX_LENGTH,
    WEIRDNESS_MAX,
    WEIRDNESS_MIN,
)
from acemusic.engine_request import DEFAULT_SONG_SECONDS

from ..auth.dependencies import CurrentUser, get_current_user, get_settings, require_tier_capability
from ..models import PRESET_PARAM_FIELDS, Job, Preset
from ..services import (
    ace_music,
    credits as credits_service,
    generation as generation_service,
    modal_songs,
    presets as preset_service,
    routing as routing_service,
    screening as screening_service,
    users as user_service,
)
from ..services.routing import ComputePreference, ComputeTarget, ComputeUnavailableError, no_engine_detail
from ..services.tiers import Capability
from ..settings import ApiSettings
from ._validators import (
    refuse_unless_editing_tools,
    require_voice_model,
    validate_format,
    validate_song_model,
    validate_time_signature,
)
from .clips import CLIP_TITLE_MAX_LENGTH
from .models import PRO_ONLY_MODELS

# Estimate heuristic (seconds): a song's wall-clock scales with its duration; a
# short sound is roughly fixed. These are advisory hints returned to the client.
_SONG_BASE_SECONDS = 30
_SOUND_BASE_SECONDS = 15

logger = logging.getLogger(__name__)

# Router-level dependency gates every route behind a valid Bearer token, so an
# unauthenticated request is rejected with 401 before any handler runs.
router = APIRouter(prefix="/generate", tags=["generation"], dependencies=[Depends(get_current_user)])


class GenerationRequest(BaseModel):
    """The full creative parameter set for a generation request.

    ``extra="forbid"`` rejects unknown keys with 422 (a client typo surfaces
    instead of being silently dropped). Numeric ranges are enforced with
    ``Field`` constraints; enum-like fields validate against the shared constants.
    """

    model_config = ConfigDict(extra="forbid")

    # US-9.5: apply a saved preset as parameter defaults; explicitly-sent
    # request fields override preset values. Never forwarded to the job.
    preset_id: str | None = None

    # US-11.1: per-request compute routing override. ``None`` and ``"auto"`` both
    # defer to the server's configured ``compute_preference`` (with fallback);
    # ``"local"``/``"remote"`` pin the target with no fallback. This is a routing
    # hint, not a creative param — never forwarded to the job's input_params.
    compute_target: Literal["auto", "local", "remote"] | None = None

    # US-25.4: sing this generation in one of the caller's trained voices. Validated
    # against the caller's library in the handler (it needs the resolved user), and
    # kept in the job params so the worker can load the adapter before submitting.
    voice_model_id: str | None = None

    # #734: the clip title from the Create form; the job processor derives one from the prompt when absent.
    title: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=CLIP_TITLE_MAX_LENGTH)] | None
    ) = None
    prompt: Annotated[str, Field(min_length=1, max_length=PROMPT_MAX_LENGTH)]
    style: Annotated[str, Field(max_length=STYLE_MAX_LENGTH)] | None = None
    lyrics: Annotated[str, Field(max_length=LYRICS_MAX_LENGTH)] | None = None
    vocal_language: Annotated[str, Field(max_length=VOCAL_LANGUAGE_MAX_LENGTH)] | None = None
    instrumental: bool = False
    bpm: Annotated[int, Field(ge=BPM_MIN, le=BPM_MAX)] | Literal["auto"] | None = None
    key: Annotated[str, Field(max_length=KEY_MAX_LENGTH)] | None = None
    time_signature: str | None = None
    # Upper bound and positivity hold for every mode; the 30s song floor is
    # enforced mode-aware below so short sounds (one-shots, loops) are allowed.
    duration: Annotated[float, Field(gt=0, le=DURATION_MAX)] | None = None
    seed: Annotated[int, Field(ge=SEED_MIN, le=SEED_MAX)] | None = None
    inference_steps: Annotated[int, Field(gt=0, le=INFERENCE_STEPS_MAX)] | None = None
    model: str | None = None
    weirdness: Annotated[int, Field(ge=WEIRDNESS_MIN, le=WEIRDNESS_MAX)] = 50
    style_influence: Annotated[int, Field(ge=STYLE_INFLUENCE_MIN, le=STYLE_INFLUENCE_MAX)] = 50
    format: str = "wav"
    thinking: bool = False
    mode: Literal["song", "sound"] = "song"
    sound_type: Literal["one-shot", "loop"] | None = None

    @field_validator("format")
    @classmethod
    def _check_format(cls, value: str) -> str:
        return validate_format(value)

    @field_validator("model")
    @classmethod
    def _check_model(cls, value: str | None) -> str | None:
        # ACE Music is a song model for new songs only, so only new-song requests take it, not the editing routes.
        return validate_song_model(value)

    @field_validator("time_signature")
    @classmethod
    def _check_time_signature(cls, value: str | None) -> str | None:
        return validate_time_signature(value)

    @model_validator(mode="after")
    def _check_mode_constraints(self) -> "GenerationRequest":
        # With a preset in play the cross-field rules can only be judged on the
        # MERGED parameter set (the preset may supply sound_type, duration, …),
        # so they are deferred to _apply_preset's re-validation, where the
        # merged model carries preset_id=None and these checks run.
        if self.preset_id is not None:
            return self
        # sound_type and mode are coupled: it is required for sounds and
        # meaningless for songs.
        if self.mode == "sound" and self.sound_type is None:
            raise ValueError("sound_type is required when mode is 'sound'")
        if self.mode == "song" and self.sound_type is not None:
            raise ValueError("sound_type must be omitted when mode is 'song'")
        # Songs have a 30s floor (full-track generation); sounds may be short.
        if self.mode == "song" and self.duration is not None and self.duration < DURATION_MIN:
            raise ValueError(f"duration must be at least {DURATION_MIN}s for songs")
        # A one-shot is a single hit with no tempo/tonal context; bpm/key apply
        # only to loops (mirrors the CLI `sounds` command).
        if self.sound_type == "one-shot" and (self.bpm is not None or self.key is not None):
            raise ValueError("bpm and key are not allowed for one-shot sounds")
        return self


class GenerationResponse(BaseModel):
    """The accepted-job acknowledgement returned with HTTP 202."""

    job_id: str
    status: Literal["queued"] = "queued"
    estimated_time_seconds: int


def estimate_seconds(request: GenerationRequest) -> int:
    """Rough wall-clock estimate for a request, in seconds (advisory)."""
    if request.mode == "sound":
        return _SOUND_BASE_SECONDS
    # A song with no length is made at the engine default (engine_request.DEFAULT_SONG_SECONDS).
    duration = request.duration if request.duration is not None else DEFAULT_SONG_SECONDS
    return _SONG_BASE_SECONDS + int(duration)


async def _create_ace_generation(request, user, settings: ApiSettings, moderation_flags) -> "GenerationResponse":
    """An ACE Music request: checked in full, then charged and queued for the ACE lane.

    Refused before the charge when the model is switched off, the plan doesn't include it, it names a custom voice (a
    voice is an adapter on our own engine), ACE would refuse it, or too many ACE requests are already waiting.
    """
    if not settings.ace_ready:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"The {request.model} model isn't available right now. You haven't been charged.",
        )
    await require_tier_capability(user.id, Capability.ACE_MUSIC)
    if request.voice_model_id is not None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=ace_music.VOICE_DETAIL)
    ace_music.check_request(
        mode=request.mode,
        prompt=request.prompt,
        style=request.style,
        lyrics=request.lyrics,
        duration=request.duration,
        instrumental=request.instrumental,
        bpm=request.bpm,
        key=request.key,
        time_signature=request.time_signature,
        seed=request.seed,
    )
    await ace_music.refuse_when_busy(settings)
    job = await credits_service.charge_and_create(
        user_id=user.id,
        cost=credits_service.ace_request_cost(settings.ace_versions),
        action_type="ace_song",
        create=lambda: generation_service.create_generation_job(
            user_id=user.id,
            params=request.model_dump(exclude_none=True, exclude={"preset_id", "compute_target", *ace_music.NOT_SENT})
            | {"ace_versions": settings.ace_versions}
            | ({"moderation_flags": moderation_flags} if moderation_flags else {}),
            compute_target=ComputeTarget.ACE,
        ),
    )
    return GenerationResponse(job_id=str(job.id), estimated_time_seconds=estimate_seconds(request))


def _apply_preset(request: GenerationRequest, preset: Preset) -> GenerationRequest:
    """Merge ``preset`` into ``request``: preset values are the base, fields the
    client explicitly sent win (``model_fields_set``, so an explicit value equal
    to a schema default still overrides). The merged set is re-validated as a
    plain request (preset_id absent), which enforces the deferred cross-field
    rules; a conflict surfaces as 422 just like any other invalid body.
    """
    base = {field: getattr(preset, field) for field in PRESET_PARAM_FIELDS if getattr(preset, field) is not None}
    explicit = {field: getattr(request, field) for field in request.model_fields_set if field != "preset_id"}
    try:
        return GenerationRequest.model_validate({**base, **explicit})
    except ValidationError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=[{"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]} for error in exc.errors()],
        ) from exc


@router.post(
    "",
    response_model=GenerationResponse,
    status_code=status.HTTP_202_ACCEPTED,
    responses={status.HTTP_503_SERVICE_UNAVAILABLE: {"description": "Compute target unavailable"}},
)
async def create_generation(
    request: GenerationRequest,
    current: CurrentUser = Depends(get_current_user),
    settings: ApiSettings = Depends(get_settings),
) -> GenerationResponse:
    """Validate the request, persist a queued job, and return its id.

    Pydantic returns 422 with field-level errors for invalid bodies; the router
    dependency returns 401 for missing/invalid tokens — both before this runs.
    """
    # The token is valid, but the principal may have been deleted (or carry a
    # malformed id). Resolve the real user before writing any user-scoped records,
    # so a stale token yields a clean 404 instead of orphaned job/workspace rows.
    user = await user_service.get_user_by_id(current.user_id)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    if request.preset_id is not None:
        # 404 for unknown/malformed/not-owned ids (never reveals other users' presets).
        preset = await preset_service.get_preset(request.preset_id, current.user_id)
        request = _apply_preset(request, preset)
    # #807: judged on the merged request, since a preset can name the model too.
    if request.model in PRO_ONLY_MODELS:
        await require_tier_capability(current.user_id, Capability.XL_MODELS)
    # US-27.1: screen the merged request (a preset can supply style/lyrics) before charging.
    moderation_flags = await screening_service.enforce(
        request.prompt, request.style, request.lyrics, request.vocal_language, request.title
    )
    # US-25.4: a voice the caller cannot use is rejected before anything is charged. Custom voices are "coming soon"
    # while editing_tools_enabled is off, since they only work with the engine on this host.
    if request.voice_model_id is not None:
        refuse_unless_editing_tools(settings)
    await require_voice_model(request.voice_model_id, str(user.id))
    if request.model == ace_music.MODEL_KEY:
        return await _create_ace_generation(request, user, settings, moderation_flags)
    # US-11.1: pick the compute target BEFORE charging credits, so an unavailable
    # backend yields a clean 503 without ever touching the balance.
    to_modal = modal_songs.forced(settings, user.id, mode=request.mode, voice_model_id=request.voice_model_id)
    if to_modal:
        # QA's go-live checks (services/modal_songs.py): this account's songs go straight to Modal.
        modal_songs.refuse_unless_available(settings, request.model)
        resolved_target = ComputeTarget.MODAL
    else:
        try:
            resolved_target = await routing_service.resolve_compute_target(
                # A trained adapter is a file on the local ACE-Step host, so a custom voice
                # pins the job there rather than being silently dropped by a remote backend.
                request_target="local" if request.voice_model_id else request.compute_target,
                preference=ComputePreference(settings.compute_preference),
                local_url=settings.local_url,
                settings=settings,
            )
        except ComputeUnavailableError as exc:
            # Distinguish a request-pinned target from the server preference so the
            # 503 doesn't report a synthetic "preference" the client never set.
            # A voice pins local just as explicitly as compute_target="local" does, so it
            # reports the same way rather than blaming a preference the caller never set.
            # A caller who chose a target is told which one; anyone else gets plain words (#339), and the routing
            # detail goes to the log for whoever runs the deployment.
            if request.compute_target in ("local", "remote") or request.voice_model_id:
                detail = f"Requested compute target '{exc.target.value}' is unavailable. You haven't been charged."
            else:
                logger.warning(
                    "No song engine available: target %s, preference %s", exc.target.value, exc.preference.value
                )
                detail = no_engine_detail(settings)
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail) from exc
        if resolved_target == ComputeTarget.REMOTE:
            # ACE-Step runs its primary model for one it hasn't loaded, so a remote job for such a model would be charged
            # and quietly made with another. Refused instead, before charging.
            if request.model is not None and request.model not in settings.runpod_model_set:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=f"The {request.model} model isn't available right now. You haven't been charged.",
                )
            # A request naming no model runs on the primary, so the #807 tier rule is judged on that model too.
            if request.model is None and settings.runpod_primary_model in PRO_ONLY_MODELS:
                await require_tier_capability(current.user_id, Capability.XL_MODELS)

    # US-9.6: credits are deducted atomically at queue time. Cost is judged on
    # the merged request, since a preset may supply the mode.
    async def charge_and_create() -> Job:
        return await credits_service.charge_and_create(
            user_id=user.id,
            cost=credits_service.get_cost(request.mode),
            action_type=request.mode,
            create=lambda: generation_service.create_generation_job(
                user_id=user.id,
                params=request.model_dump(exclude_none=True, exclude={"preset_id", "compute_target"})
                | ({"moderation_flags": moderation_flags} if moderation_flags else {}),
                compute_target=resolved_target,
            ),
        )

    if to_modal:
        async with modal_songs.daily_place(settings):
            job = await charge_and_create()
    else:
        job = await charge_and_create()
    return GenerationResponse(job_id=str(job.id), estimated_time_seconds=estimate_seconds(request))
