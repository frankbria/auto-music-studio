"""Public list of the editing tools switched on (``GET /api/v1/editing/modes``), for the app's song menus.

The app shows a tool only when it is listed here; the API still refuses an unlisted one before charging
(``services/editing_modes.py``). No auth: which tools exist is not sensitive.
"""

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from ..auth.dependencies import get_settings
from ..services import editing_modes
from ..settings import ApiSettings

router = APIRouter(prefix="/editing", tags=["editing"])


class EditingModesResponse(BaseModel):
    modes: list[str]


@router.get("/modes", response_model=EditingModesResponse)
def list_editing_modes(settings: ApiSettings = Depends(get_settings)) -> EditingModesResponse:
    return EditingModesResponse(modes=sorted(editing_modes.enabled_modes(settings)))
