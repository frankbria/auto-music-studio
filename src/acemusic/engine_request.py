"""Translate the app's song request into the fields ACE-Step's ``/release_task`` reads.

ACE-Step 1.5 ignores fields it doesn't know. Several of the app's (``style``,
``instrumental``, ``weirdness``, ``style_influence``) have no field of their own there, so
without this step they never reached the song engine. Both engine clients (the local
:class:`acemusic.client.AceStepClient` and :class:`acemusic.runpod_client.RunPodClient`)
pass their payload through :func:`release_task_fields` so the two paths behave alike.

What ACE-Step does with each field is in the fork's ``acestep/api/http/release_task_*``
and ``acestep/api/llm_generation_inputs.py``.
"""

from __future__ import annotations

from typing import Any

# ACE-Step treats empty lyrics or exactly "[inst]" / "[instrumental]" as instrumental.
INSTRUMENTAL_LYRICS = "[Instrumental]"

# Weirdness 0-100 maps onto the language model's sampling temperature: 50 gives 1.0,
# inside the 0.9-1.1 the fork's docs suggest for diversity (docs/en/INFERENCE.md).
_TEMPERATURE_LOW = 0.7
_TEMPERATURE_HIGH = 1.3
DEFAULT_LM_TEMPERATURE = 1.0

# A song with no length set gets this one. Left to itself, ACE-Step's language model picks
# a length of up to 480 s (24 GB cards) or 600 s (48 GB) (fork gpu_config.py), past the
# app's 240 s limit (constants.DURATION_MAX); an explicit length bounds the GPU time too.
DEFAULT_SONG_SECONDS = 120.0

# Our own flag, not ACE-Step's: the worker (docker/handler.py) and the local client ask
# ACE-Step's /v1/create_sample for lyrics first, then make the song with the length above.
# ACE-Step's own sample mode would also pick the length itself, unbounded by ours.
WRITE_LYRICS = "write_lyrics"

# Added to the description for the one retry when written lyrics have no words to sing.
# docker/handler.py keeps its own copy: the worker image does not ship acemusic.
VOCAL_HINT = "A song with sung vocals and full lyrics: verses and a chorus."

# Fields ACE-Step has no use for once they are translated.
_DROPPED = ("style", "instrumental", "weirdness", "style_influence")


def lm_temperature(weirdness: Any) -> float:
    """The LM temperature for a 0-100 weirdness; the default when it is missing or not a number."""
    try:
        value = float(weirdness)
    except (TypeError, ValueError):
        return DEFAULT_LM_TEMPERATURE
    value = min(100.0, max(0.0, value))
    return round(_TEMPERATURE_LOW + (_TEMPERATURE_HIGH - _TEMPERATURE_LOW) * value / 100.0, 2)


def has_sung_words(lyrics: Any) -> bool:
    """True when ``lyrics`` holds a line to sing, not only ``[section]`` or ``(direction)`` lines.

    For a piano or ambient description the language model can answer with section tags
    alone ("[Piano Intro]", "[Instrumental Section]"), which makes an instrumental song.
    """
    if not isinstance(lyrics, str):
        return False
    for line in lyrics.splitlines():
        text = line.strip()
        if not text:
            continue
        if (text.startswith("[") and text.endswith("]")) or (text.startswith("(") and text.endswith(")")):
            continue
        return True
    return False


def vocal_hint_query(prompt: str) -> str:
    """The description for the lyrics retry: the prompt with :data:`VOCAL_HINT` added."""
    prompt = (prompt or "").strip()
    return f"{prompt.rstrip('.')}. {VOCAL_HINT}" if prompt else VOCAL_HINT


def _fold_style(prompt: str, style: str) -> str:
    """Add the style text to the prompt, unless the prompt already holds it."""
    if not style or style.lower() in prompt.lower():
        return prompt
    return f"{prompt}, {style}" if prompt else style


def _is_song(payload: dict[str, Any]) -> bool:
    """A plain text-to-music song (not sounds mode, not an edit of existing audio)."""
    return payload.get("task_type", "text2music") == "text2music" and payload.get("mode") in (None, "song")


def release_task_fields(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``payload`` with the app's fields turned into ACE-Step's.

    - ``style`` is folded into ``prompt``, the only text ACE-Step reads as the style.
    - ``instrumental`` becomes ``[Instrumental]`` lyrics; ACE-Step decides instrumental
      from the lyrics alone.
    - A song with vocals and no lyrics is marked ``write_lyrics``: the engine client asks
      ACE-Step for lyrics from the prompt before making the song.
    - A song with real lyrics turns on ``use_format``, which polishes caption and lyrics.
    - A song always carries a length: the user's, else :data:`DEFAULT_SONG_SECONDS`.
    - Every song is made with ``thinking`` on: the language model plans the music before
      the music model renders it. The owner chose this on 25 Dec after a side-by-side
      listen; it costs about 5 s more per song on a warm worker. ACE-Step skips the
      language model for edits of existing audio anyway, so only songs get it.
    - A seed of 0 or more sends ``use_random_seed: false``; ACE-Step ignores a seed otherwise.
    - ``weirdness`` becomes ``lm_temperature`` (default 1.0). ``style_influence`` has no
      equivalent for the turbo model (its guidance setting is non-turbo only) and is dropped.
    """
    out = dict(payload)
    prompt = (out.get("prompt") or "").strip()
    style = (out.get("style") or "").strip()
    out["prompt"] = _fold_style(prompt, style)

    lyrics = (out.get("lyrics") or "").strip()
    if out.get("instrumental"):
        out["lyrics"] = INSTRUMENTAL_LYRICS
    elif _is_song(out):
        if lyrics:
            out["use_format"] = True
        else:
            out.pop("lyrics", None)
            out[WRITE_LYRICS] = True
    if _is_song(out) and not out.get("audio_duration"):
        out["audio_duration"] = DEFAULT_SONG_SECONDS
    if _is_song(out):
        out["thinking"] = True

    seed = out.get("seed")
    if isinstance(seed, int) and not isinstance(seed, bool) and seed >= 0:
        out["use_random_seed"] = False

    out["lm_temperature"] = lm_temperature(out.get("weirdness"))
    for field in _DROPPED:
        out.pop(field, None)
    return out
