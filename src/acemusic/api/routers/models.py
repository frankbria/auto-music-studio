"""Public models-list router (US-16.4), mounted under ``/api/v1/models``.

Exposes the ACE-Step model registry (:data:`acemusic.constants.MODELS`) with
display-friendly metadata so the web creation UI can render a model selector
without hard-coding model details on the frontend. Keeping display name,
category, and the Pro-tier flag server-side means new models or re-grouping
ship without a frontend change.

The endpoint is **public** (no auth): model info is not sensitive, and the
selector renders before a user is necessarily authenticated. The ``pro_only``
flag is what ``POST /generate`` enforces (#807), through :data:`PRO_ONLY_MODELS`.

``available`` says whether the configured engine can run a model. Where RunPod is the preferred engine, that is
the models it has loaded (``ACEMUSIC_API_RUNPOD_MODELS``): ``POST /generate`` refuses any other there, so the
selector shows them as coming soon. Anywhere else (local, staging) every model stays available, as before.

It follows the configured preference, not the engine a song ends up on. Under ``local_first`` with the local engine
down, a song falls back to RunPod and an unloaded model is refused there before any charge: that refusal is the
backstop, so the picker offering it is not a bug.
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from acemusic.constants import MODELS

from ..auth.dependencies import get_settings
from ..services import ace_music, credits as credits_service
from ..services.tiers import Capability
from ..settings import ApiSettings

router = APIRouter(prefix="/models", tags=["models"])

# Display metadata layered over the raw MODELS registry. Keyed by model key.
# ``category`` drives the UI grouping; ``pro_only`` marks the premium XL tier.
# Source-of-truth model data (description, vram, steps, dit_size) still comes
# from constants.MODELS so the two can't drift on the technical facts.
_DISPLAY: dict[str, dict[str, object]] = {
    "turbo": {"display_name": "Turbo Model", "category": "Turbo", "pro_only": False},
    "base": {"display_name": "Standard Model", "category": "Standard", "pro_only": False},
    "sft": {"display_name": "Standard Model (Fine-tuned)", "category": "Standard", "pro_only": False},
    "xl-base": {"display_name": "Latest Model (XL)", "category": "XL", "pro_only": True},
    "xl-sft": {"display_name": "Latest Model (XL, Fine-tuned)", "category": "XL", "pro_only": True},
    "xl-turbo": {"display_name": "Turbo XL", "category": "XL", "pro_only": True},
}


class ModelInfo(BaseModel):
    """One selectable model variant with display + technical metadata."""

    key: str
    display_name: str
    category: str
    description: str
    pro_only: bool
    #: The plan capability a locked model needs, so the upgrade prompt names the right thing.
    capability: str | None = None
    #: What one request costs, when the model has its own price (ACE Music); None means the standard song price.
    credits: float | None = None
    available: bool = True
    vram: str
    steps: str
    dit_size: str


class ModelsListResponse(BaseModel):
    """All available models for the creation-mode selector."""

    models: list[ModelInfo]


def _build_models() -> list[ModelInfo]:
    out: list[ModelInfo] = []
    for key, meta in MODELS.items():
        display = _DISPLAY.get(
            key,
            # Fallback so a model added to MODELS without display metadata still
            # renders (un-grouped, non-Pro) rather than vanishing from the list.
            {"display_name": key, "category": "Other", "pro_only": False},
        )
        out.append(
            ModelInfo(
                key=key,
                display_name=str(display["display_name"]),
                category=str(display["category"]),
                description=meta["description"],
                pro_only=bool(display["pro_only"]),
                capability=Capability.XL_MODELS.value if display["pro_only"] else None,
                vram=meta["vram"],
                steps=meta["steps"],
                dit_size=meta["dit_size"],
            )
        )
    # ACE Music v1.1 Preview runs at ACE, not on our engine, so it has no VRAM or steps of ours to show.
    out.append(
        ModelInfo(
            key=ace_music.MODEL_KEY,
            display_name=ace_music.DISPLAY_NAME,
            category="ACE Music",
            description=ace_music.DESCRIPTION,
            pro_only=True,
            capability=Capability.ACE_MUSIC.value,
            vram="hosted",
            steps="hosted",
            dit_size="hosted",
        )
    )
    return out


# MODELS and _DISPLAY are immutable module constants, so the response is built
# once at import time rather than per request.
_MODELS_LIST: list[ModelInfo] = _build_models()

#: The models a free account may not generate with (#807), from the same flag the selector shows as a lock.
PRO_ONLY_MODELS = frozenset(model.key for model in _MODELS_LIST if model.pro_only and model.key != ace_music.MODEL_KEY)


def available_models(settings: ApiSettings) -> frozenset[str] | None:
    """The models the preferred engine can run, or ``None`` when nothing limits them (no RunPod preference)."""
    if settings.runpod_enabled and settings.compute_preference in ("remote_only", "remote_first"):
        return settings.runpod_model_set
    return None


@router.get("", response_model=ModelsListResponse)
def list_models(settings: ApiSettings = Depends(get_settings)) -> ModelsListResponse:
    """Return all model variants with display metadata for the UI selector, marking those the engine can't run.

    ACE Music is left out entirely until it is switched on with its key: no name or price shows before go-live, and
    ``POST /generate`` refuses it before any charge meanwhile."""
    limit = available_models(settings)

    def available(model: ModelInfo) -> bool:
        # ACE Music is listed only while it is switched on (below), so listed means available.
        if model.key == ace_music.MODEL_KEY:
            return True
        return limit is None or model.key in limit

    def update(model: ModelInfo) -> dict:
        if model.key == ace_music.MODEL_KEY:
            # Its price follows the number of songs a request makes.
            return {"available": available(model), "credits": credits_service.ace_request_cost(settings.ace_versions)}
        return {"available": available(model)}

    return ModelsListResponse(
        models=[
            model.model_copy(update=update(model))
            for model in _MODELS_LIST
            if model.key != ace_music.MODEL_KEY or settings.ace_ready
        ]
    )
