"""Public list of the editing tools switched on (``GET /api/v1/editing/modes``), for the app's song menus.

The app shows a tool only when it is listed here; the API still refuses an unlisted one before charging
(``services/editing_modes.py``). ``extraction`` lists stems and MIDI when they run, on this host or on the worker
(``services/availability.py``). No auth: which tools exist is not sensitive.
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from ..auth.dependencies import get_settings
from ..services import availability, editing_modes, extraction_modes
from ..settings import ApiSettings

router = APIRouter(prefix="/editing", tags=["editing"])


class EditingModesResponse(BaseModel):
    modes: list[str]
    extraction: list[str]


@router.get("/modes", response_model=EditingModesResponse)
def list_editing_modes(settings: ApiSettings = Depends(get_settings)) -> EditingModesResponse:
    extraction = [
        mode
        for mode, available in (
            (extraction_modes.MIDI, availability.midi_available),
            (extraction_modes.STEMS, availability.stems_available),
        )
        if available(settings)
    ]
    return EditingModesResponse(modes=sorted(editing_modes.enabled_modes(settings)), extraction=extraction)
