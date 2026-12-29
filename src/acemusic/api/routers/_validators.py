"""Validator helpers shared by the generation, iterative and preset schemas.

Both ``GenerationRequest`` and ``_PresetParams`` validate the same enum-like
fields against :mod:`acemusic.constants`; delegating to these functions keeps
the two schemas from drifting. ``None`` passes through so the same helper
serves required fields (generation's ``format``) and nullable preset fields.

:func:`require_voice_model` is the odd one out — it does a database lookup and
raises ``HTTPException`` rather than ``ValueError``, because a voice can only be
checked once the caller is resolved. It lives here so the generation and
iterative routers apply exactly the same rule (US-25.4).
"""

from fastapi import Depends, HTTPException, status

from acemusic.constants import VALID_FORMATS, VALID_MODELS, VALID_TIME_SIGNATURES

from ..auth.dependencies import get_settings, require_tier_capability
from ..services import ace_music, editing_modes, voice_models as voice_service
from ..services.tiers import Capability
from ..settings import ApiSettings

# The formats a new song or sound can be made in. The music server writes the other formats in
# VALID_FORMATS through a save step that fails after the GPU work, so until each is proven there,
# only WAV is accepted. Downloads still convert a finished song to MP3 or FLAC on the song page.
GENERATION_FORMATS = frozenset({"wav"})

FORMAT_NOT_YET_MESSAGE = (
    "New songs are made as WAV for now; other formats are coming. "
    "To get an MP3, download the song as MP3 from its song page."
)


def validate_format(value: str | None) -> str | None:
    if value is not None and value not in VALID_FORMATS:
        raise ValueError(f"format must be one of {sorted(VALID_FORMATS)}")
    if value is not None and value not in GENERATION_FORMATS:
        raise ValueError(FORMAT_NOT_YET_MESSAGE)
    return value


def validate_model(value: str | None) -> str | None:
    if value is not None and value not in VALID_MODELS:
        raise ValueError(f"model must be one of {sorted(VALID_MODELS)}")
    return value


def validate_song_model(value: str | None) -> str | None:
    """A model for a new song: ours, or ACE Music v1.1 Preview. ACE makes new songs only, so the editing routes keep
    :func:`validate_model`. Whether the user's plan includes the model is checked when a song is requested."""
    return value if value == ace_music.MODEL_KEY else validate_model(value)


def validate_time_signature(value: str | None) -> str | None:
    if value is not None and value not in VALID_TIME_SIGNATURES:
        raise ValueError(f"time_signature must be one of {sorted(VALID_TIME_SIGNATURES)}")
    return value


EDITING_COMING_SOON_DETAIL = "Editing tools and custom voices are coming soon. You haven't been charged."


def refuse_unless_editing_tools(settings: ApiSettings) -> None:
    """503 while the editing tools and custom voices are switched off (``editing_tools_enabled``).

    Called before anything is charged or queued, so a refused request never costs credits or leaves a job to fail.
    """
    if not settings.editing_tools_enabled:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=EDITING_COMING_SOON_DETAIL)


def refuse_unless_available(available: bool, detail: str) -> None:
    """503 with ``detail`` when this deployment can't run the feature (see ``services.availability``).

    Called before anything is charged or queued, like :func:`refuse_unless_editing_tools`.
    """
    if not available:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)


def require_editing_tools(settings: ApiSettings = Depends(get_settings)) -> None:
    """Router or route dependency form of :func:`refuse_unless_editing_tools`."""
    refuse_unless_editing_tools(settings)


def require_editing_mode(mode: str):
    """Route dependency: 503 before charging unless ``mode`` is switched on (``services/editing_modes.py``)."""

    def _require(settings: ApiSettings = Depends(get_settings)) -> None:
        if not editing_modes.mode_enabled(settings, mode):
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=editing_modes.MODE_OFF_DETAIL)

    return _require


async def require_voice_model(voice_model_id: str | None, user_id: str) -> None:
    """Reject a generation naming a voice the caller cannot sing with (US-25.4).

    Runs *before* credits are deducted, so an unusable voice never costs anything.
    404 covers both "no such id" and "someone else's voice"; a voice that exists but
    is still training is a 409, which is a different thing to tell the musician.

    US-26.2 adds the tier check here rather than as a router dependency, because this is
    conditional on an *argument*: generating without a voice is free-tier work, and only
    naming one is Pro. Checked before the lookup, so the 403 does not depend on whether
    the voice exists.
    """
    if voice_model_id is None:
        return

    await require_tier_capability(user_id, Capability.VOICE_MODELS)

    try:
        await voice_service.weights_for(voice_model_id, user_id)
    except voice_service.VoiceModelNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except voice_service.VoiceModelNotReadyError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
