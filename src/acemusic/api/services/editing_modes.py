"""Which editing tools are switched on: one switch per mode, ``ACEMUSIC_API_EDITING_MODES``.

Each tool goes live on its own, after a live check, by adding its name to the list (``extend,cover``) and recreating
the api container, and goes off the same way. Unset or empty, every mode is off. The app shows only the modes the API
lists (``GET /api/v1/editing/modes``), and the API refuses any other before charging.

Only the modes the RunPod worker's model can run may be listed. Add vocal needs a task only the base model has, and
mashup is not an engine task at all, so those names (and any unknown name) are dropped with a log line at startup,
never treated as on.

``editing_tools_enabled`` stays the switch for a deployment with an engine on the API's own host: there every mode,
custom voices included, works, so it turns them all on.
"""

from __future__ import annotations

import logging

from ..settings import ApiSettings

logger = logging.getLogger(__name__)

#: The modes that can be switched on, as the API names them (the app's replace-section is the repaint mode).
SWITCHABLE_MODES = ("extend", "cover", "remix", "repaint", "full-song", "sample")

#: Modes that exist but can't be switched on with this list, and why.
REFUSED_MODES = {
    "add-vocal": "it needs a task only the base model runs, and the worker loads turbo",
    "mashup": "mashup is not a task the engine runs",
}

#: Every iterative mode, for a deployment with a co-located engine (``editing_tools_enabled``).
ALL_MODES = (*SWITCHABLE_MODES, *REFUSED_MODES)

MODE_OFF_DETAIL = "This editing tool is coming soon. You haven't been charged."


def parse(raw: str | None) -> tuple[frozenset[str], list[str]]:
    """The modes ``raw`` switches on, and a reason for each name it dropped."""
    enabled: set[str] = set()
    dropped: list[str] = []
    for name in (part.strip().lower() for part in (raw or "").split(",")):
        if not name:
            continue
        if name in SWITCHABLE_MODES:
            enabled.add(name)
        elif name in REFUSED_MODES:
            dropped.append(f"{name!r} can't be switched on: {REFUSED_MODES[name]}")
        else:
            dropped.append(f"{name!r} is not an editing mode (known: {', '.join(SWITCHABLE_MODES)})")
    return frozenset(enabled), dropped


def enabled_modes(settings: ApiSettings) -> frozenset[str]:
    """The modes this deployment runs."""
    if settings.editing_tools_enabled:
        return frozenset(ALL_MODES)
    return parse(settings.editing_modes)[0]


def mode_enabled(settings: ApiSettings, mode: str) -> bool:
    return mode in enabled_modes(settings)


def log_at_startup(settings: ApiSettings) -> None:
    """Say which modes are on, and loudly which listed names were dropped, so a typo never passes as a switch-on."""
    modes, dropped = parse(settings.editing_modes)
    for reason in dropped:
        logger.warning("ACEMUSIC_API_EDITING_MODES: %s; ignored", reason)
    if settings.editing_tools_enabled:
        logger.info("Editing modes on: all (editing_tools_enabled, a co-located engine)")
    else:
        logger.info("Editing modes on: %s", ", ".join(sorted(modes)) or "none")
