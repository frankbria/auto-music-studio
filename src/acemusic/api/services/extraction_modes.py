"""Which of stems and MIDI run on the RunPod worker: one switch each, ``ACEMUSIC_API_EXTRACTION_MODES``.

Each goes live on its own, after a live check, by adding its name to the list (``stems,midi``) and recreating the api
container, and goes off the same way. Unset or empty, both are off: the API refuses them before charging with the
approved "coming soon" wording (``services/availability.py``). An unknown name is dropped with a log line at startup,
never treated as on.

A listed mode runs on the worker only when RunPod and source staging are both configured (the worker needs a link to
the song); without them it stays off. A host with the stems or MIDI libraries installed still runs them itself.
"""

from __future__ import annotations

import logging

from ..settings import ApiSettings

logger = logging.getLogger(__name__)

STEMS = "stems"
MIDI = "midi"
SWITCHABLE_MODES = (STEMS, MIDI)


def parse(raw: str | None) -> tuple[frozenset[str], list[str]]:
    """The modes ``raw`` switches on, and a reason for each name it dropped."""
    enabled: set[str] = set()
    dropped: list[str] = []
    for name in (part.strip().lower() for part in (raw or "").split(",")):
        if not name:
            continue
        if name in SWITCHABLE_MODES:
            enabled.add(name)
        else:
            dropped.append(f"{name!r} is not a stems or MIDI mode (known: {', '.join(SWITCHABLE_MODES)})")
    return frozenset(enabled), dropped


def remote_enabled(settings: ApiSettings, mode: str) -> bool:
    """True when ``mode`` is switched on and the worker can be reached with the song (RunPod and staging set)."""
    return mode in parse(settings.extraction_modes)[0] and settings.runpod_enabled and settings.staging_enabled


def log_at_startup(settings: ApiSettings) -> None:
    """Say which modes run on the worker, and loudly what was dropped or can't run, so a typo never passes as on."""
    modes, dropped = parse(settings.extraction_modes)
    for reason in dropped:
        logger.warning("ACEMUSIC_API_EXTRACTION_MODES: %s; ignored", reason)
    if modes and not (settings.runpod_enabled and settings.staging_enabled):
        logger.warning(
            "ACEMUSIC_API_EXTRACTION_MODES lists %s, but RunPod or source staging isn't configured: they stay off",
            ", ".join(sorted(modes)),
        )
        return
    logger.info("Stems and MIDI on the worker: %s", ", ".join(sorted(modes)) or "none")
