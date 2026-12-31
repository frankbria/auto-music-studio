"""Clip access and CRUD service (US-9.3, US-9.4).

Resolves a clip for audio retrieval and enforces the visibility rules from
issue #77: a clip that does not exist (or has a malformed id) is 404; another
user's private clip is 403; the owner and any authenticated user (for public
clips) get the clip back.

CRUD (issue #78) is stricter: list/get/update/delete are owner-scoped, so
another user's clip — public or not — is a plain 404. Public visibility only
ever applies to the audio endpoint.
"""

import asyncio
import logging
import re
from datetime import datetime
from pathlib import Path
from typing import Literal

from beanie import PydanticObjectId
from beanie.operators import In
from fastapi import HTTPException, status

from acemusic.constants import BPM_MAX, BPM_MIN
from acemusic.storage import get_storage_backend

from ..models import ArtworkOption, Clip, User, VisibilityState
from ..tasks.common import store_clip
from . import (
    daw_export as daw_export_service,
    screening,
    users as user_service,
    workspaces as workspace_service,
)
from .common import coerce_object_id

logger = logging.getLogger(__name__)

# US-24.5: the plugin pushes finished DAW clips back to the workspace. Bounded because
# the whole body is buffered to sniff and store it; a few minutes of WAV fits easily.
CLIP_UPLOAD_MAX_BYTES = 200 * 1024 * 1024

#: Container signatures, checked against the bytes rather than the filename or the
#: client's content type — both are caller-controlled and neither is evidence.
_AUDIO_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    "wav": (b"RIFF",),
    "flac": (b"fLaC",),
    "mp3": (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xfa"),
}


def sniff_audio_format(data: bytes) -> str | None:
    """Return "wav"/"flac"/"mp3" for ``data``, or None when it is not one of them.

    A WAV is only accepted when the RIFF header actually declares WAVE, so a RIFF AVI
    cannot be pushed in as audio.
    """
    if len(data) < 12:
        return None
    if data[:4] == b"RIFF":
        return "wav" if data[8:12] == b"WAVE" else None
    for fmt, signatures in _AUDIO_SIGNATURES.items():
        if fmt == "wav":
            continue
        if any(data.startswith(signature) for signature in signatures):
            return fmt
    return None


# US-10.6: cap ancestry traversal so a corrupt/cyclic graph can never walk
# unboundedly. 50 levels is the documented maximum lineage depth.
MAX_LINEAGE_DEPTH = 50

# US-14.4: relative major/minor pairs ("C major" shares notes with "A minor"),
# so a clip in one key is musically similar to a clip in its relative. Stored
# both directions for an O(1) lookup; keys are compared lowercased.
RELATIVE_KEYS: dict[str, str] = {
    "c major": "a minor",
    "g major": "e minor",
    "d major": "b minor",
    "a major": "f# minor",
    "e major": "c# minor",
    "b major": "g# minor",
    "f# major": "d# minor",
    "db major": "bb minor",
    "ab major": "f minor",
    "eb major": "c minor",
    "bb major": "g minor",
    "f major": "d minor",
}
RELATIVE_KEYS.update({v: k for k, v in list(RELATIVE_KEYS.items())})

# US-14.4: a similar clip must share at least one style tag with the seed or sit
# within this fraction of its BPM (acceptance criteria). The same window gates
# the BPM scoring bonus.
BPM_PROXIMITY = 0.10


def keys_are_related(key1: str | None, key2: str | None) -> bool:
    """True if two musical keys are identical or a relative major/minor pair.

    None for either side means "unknown key" — not a match. Comparison is
    case-insensitive ("C major" == "c MAJOR").
    """
    if key1 is None or key2 is None:
        return False
    k1, k2 = key1.strip().lower(), key2.strip().lower()
    return k1 == k2 or RELATIVE_KEYS.get(k1) == k2


def compute_similarity_score(seed: Clip, candidate: Clip) -> int:
    """Score ``candidate`` against ``seed`` (US-14.4): higher = more similar.

    +1 per shared style tag (case-insensitive), +1 if BPM is within
    ``BPM_PROXIMITY``, +1 if the keys are related, +1 if model *and*
    generation_mode both match. Criteria where the seed's field is unset
    (None/empty) are skipped — they neither add nor subtract — so a sparsely
    tagged seed still ranks candidates by what it does have.
    """
    score = 0
    if seed.style_tags:
        seed_tags = {t.lower() for t in seed.style_tags}
        cand_tags = {t.lower() for t in candidate.style_tags}
        score += len(seed_tags & cand_tags)
    if seed.bpm and candidate.bpm is not None and abs(candidate.bpm - seed.bpm) <= seed.bpm * BPM_PROXIMITY:
        score += 1
    if keys_are_related(seed.key, candidate.key):
        score += 1
    if (
        seed.model
        and seed.generation_mode
        and seed.model == candidate.model
        and seed.generation_mode == candidate.generation_mode
    ):
        score += 1
    return score


async def find_similar_clips(
    clip_id: str,
    user_id: str,
    scope: Literal["mine", "public", "all"] = "all",
    limit: int = 20,
) -> tuple[list[Clip], int]:
    """Return clips similar to ``clip_id`` plus the total number of candidates.

    The seed is resolved with :func:`get_clip_for_audio_access`, so any clip the
    caller may see (their own, or a public one) can seed a radio queue (404
    unknown, 403 another user's private clip). ``scope`` limits the candidate
    pool to the caller's clips (``mine``), public clips (``public``), or both
    (``all``).

    Candidates must clear the base-similarity bar — share a style tag or fall
    within ``BPM_PROXIMITY`` of the seed's BPM — then are scored and sorted in
    Python (descending score, newest first as a tiebreak). A seed with neither
    tags nor BPM has no bar to match, so the result is empty.
    """
    seed = await get_clip_for_audio_access(clip_id, user_id)

    similarity_clauses: list[dict] = []
    if seed.style_tags:
        # Match tags case-insensitively so the DB filter agrees with the
        # case-insensitive scorer (and with list_clips' style filter). An
        # anchored IGNORECASE regex is an exact tag match ignoring case; $in
        # keeps a candidate if any of its tags matches any of the seed's.
        tag_patterns = [re.compile(f"^{re.escape(tag)}$", re.IGNORECASE) for tag in seed.style_tags]
        similarity_clauses.append({"style_tags": {"$in": tag_patterns}})
    if seed.bpm:
        similarity_clauses.append(
            {"bpm": {"$gte": seed.bpm * (1 - BPM_PROXIMITY), "$lte": seed.bpm * (1 + BPM_PROXIMITY)}}
        )
    if not similarity_clauses:
        return [], 0

    owner = PydanticObjectId(user_id)
    if scope == "mine":
        scope_clause: dict = {"user_id": owner}
    elif scope == "public":
        scope_clause = await public_clip_filter()
    else:
        scope_clause = {"$or": [{"user_id": owner}, await public_clip_filter()]}

    query = {
        "$and": [
            scope_clause,
            {"$or": similarity_clauses},
            {"_id": {"$ne": seed.id}},
            {"full_song_of": None, "stems_of": None},
        ]
    }
    candidates = await Clip.find(query).to_list()
    candidates.sort(key=lambda c: (compute_similarity_score(seed, c), c.created_at), reverse=True)
    return candidates[:limit], len(candidates)


async def get_clip_for_audio_access(clip_id: str, current_user_id: str) -> Clip:
    """Return ``clip_id``'s clip if ``current_user_id`` may retrieve its audio.

    Raises 404 for malformed/unknown ids and 403 for another user's *private*
    clip (US-20.7: unlisted and public both allow non-owner access — unlisted
    is "link sharing", not "hidden"). Unlike jobs (which 404 to hide existence),
    clips deliberately distinguish 403 so sharing flows can tell "ask the owner"
    from "gone".
    """
    oid = coerce_object_id(clip_id)
    clip = await Clip.get(oid) if oid is not None else None
    if clip is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clip not found.")
    if str(clip.user_id) != current_user_id and clip.visibility == VisibilityState.PRIVATE:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This clip is private.")
    return clip


async def get_clip_for_streaming(clip_id: str, current_user_id: str | None) -> Clip:
    """Resolve a clip for the public streaming endpoint (US-14.2).

    Authenticated requests follow :func:`get_clip_for_audio_access` (404 for
    unknown, 403 for another user's private clip). Anonymous requests
    (``current_user_id is None``) may reach public *and* unlisted clips — an
    unlisted clip is link-shared, so its direct link must open for a signed-out
    recipient (US-20.7, AC5). A private or unknown clip is an indistinguishable
    404 so the endpoint never reveals a private clip's existence to a stranger.
    An admin may reach any clip, so the moderation queue can play what it reviews (US-27.3).
    """
    oid = coerce_object_id(clip_id)
    clip = await Clip.get(oid) if oid is not None else None
    if clip is None:
        raise _clip_not_found()
    if clip.visibility != VisibilityState.PRIVATE:
        return clip
    if current_user_id is None:
        raise _clip_not_found()
    if str(clip.user_id) == current_user_id or await is_active_admin(current_user_id):
        return clip
    raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This clip is private.")


async def is_active_admin(user_id: str) -> bool:
    # Looked up only when access would otherwise be refused, so ordinary streams pay nothing (US-27.3).
    user = await user_service.get_user_by_id(user_id)
    return user is not None and user.is_admin and user.banned_at is None


async def public_clip_filter() -> dict:
    """The public pool every public listing reads (#651): public, not removed, owner not banned.

    Moderation already makes a removed clip and a banned owner's clips private; this checks both
    itself, so a clip written around those paths still stays out of every listing.
    """
    # Both copies must agree, so a writer that sets one without the other can't leak a clip. A missing
    # visibility ($in matches null) is a clip written before US-20.7, which only ever had is_public.
    return {
        "is_public": True,
        "visibility": {"$in": [VisibilityState.PUBLIC.value, None]},
        "removed_at": None,
        "owner_banned_at": None,
        "full_song_of": None,
        "stems_of": None,
    }


def ensure_not_removed(clip: Clip) -> None:
    """403 for a clip moderation took down (US-27.3): its owner may not publish or distribute it again."""
    if clip.removed_at is not None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="This clip was removed by moderation.")


async def take_down_visible(query: dict, banned_at: datetime) -> int:
    """Make every non-private clip matching ``query`` private and removed (the US-27.3 ban sweep); returns how many.

    A private clip is left alone (one predating US-20.7, with no visibility key, is swept and comes back private).
    Each clip records what it was taken down from, and ``removed_at`` is the ban's own stamp, so :func:`restore_ban_sweep` finds exactly these (#581).
    """
    # Pre-US-20.7 clips have no visibility key; is_public is what they were.
    was = {
        "$ifNull": [
            "$visibility",
            {"$cond": ["$is_public", VisibilityState.PUBLIC.value, VisibilityState.PRIVATE.value]},
        ]
    }
    result = await Clip.get_pymongo_collection().update_many(
        {**query, "visibility": {"$ne": VisibilityState.PRIVATE.value}},
        [
            {
                "$set": {
                    "visibility_before_ban": was,
                    "visibility": VisibilityState.PRIVATE.value,
                    "is_public": False,
                    "removed_at": banned_at,
                    # Also on the release path's takedown of a banned owner's clip, not just the ban's own sweep (#655).
                    "owner_banned_at": banned_at,
                }
            }
        ],
    )
    return result.modified_count


async def hand_over_ban_sweep(user_id: PydanticObjectId, swept_with: datetime) -> datetime | None:
    """Settle clips a ban's sweep took down after the ban stopped being the one in force (#581); returns the
    stamp now in force. Unbanned: put them back, which the unban, running first, found nothing of. Banned
    again: restamp them with that ban, whose unban then restores them."""
    in_force = await settle_owner_stamp(user_id)
    if in_force == swept_with:
        return in_force
    if in_force is None:
        await restore_ban_sweep(user_id, swept_with)
    else:
        await Clip.find({"user_id": user_id, "removed_at": swept_with, "visibility_before_ban": {"$ne": None}}).update(
            {"$set": {"removed_at": in_force}}
        )
    return in_force


async def settle_owner_stamp(user_id: PydanticObjectId) -> datetime | None:
    """Set ``owner_banned_at`` on every clip of theirs to their ban state now, and return that state (#655).

    Every path that bans, unbans or takes down for a ban ends with this, so whichever runs last leaves the stamps
    right; startup runs it too (``moderation.reconcile_owner_stamps``), which heals a process that died between.
    """
    stamp = await _ban_state(user_id)
    while True:
        await Clip.find({"user_id": user_id, "owner_banned_at": {"$ne": stamp}}).update(
            {"$set": {"owner_banned_at": stamp}}
        )
        # A ban or unban landing between the read and the write would be overwritten; read again and follow it.
        now = await _ban_state(user_id)
        if now == stamp:
            return stamp
        stamp = now


async def _ban_state(user_id: PydanticObjectId) -> datetime | None:
    owner = await User.get(user_id)
    return owner.banned_at if owner else None


async def restore_ban_sweep(user_id: PydanticObjectId, banned_at: datetime) -> int:
    """Put back what the ban stamped ``banned_at`` took down; returns how many. A removal since restamped is kept."""
    result = await Clip.get_pymongo_collection().update_many(
        {"user_id": user_id, "removed_at": banned_at, "visibility_before_ban": {"$ne": None}},
        [
            {
                "$set": {
                    "visibility": "$visibility_before_ban",
                    "is_public": {"$eq": ["$visibility_before_ban", VisibilityState.PUBLIC.value]},
                    "removed_at": None,
                    "visibility_before_ban": None,
                }
            }
        ],
    )
    return result.modified_count


def _clip_not_found() -> HTTPException:
    return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clip not found.")


def native_format(clip: Clip) -> str:
    """The clip's stored audio format: the ``format`` field, falling back to
    the ``file_path`` suffix (legacy/imported documents may lack the field),
    then to wav."""
    return (clip.format or Path(clip.file_path).suffix.lstrip(".") or "wav").lower()


def media_cache_control(clip: Clip) -> str:
    """``Cache-Control`` for a clip's streamed media (audio, cover art).

    Access-controlled: a shorter max-age bounds how long a shared cache keeps
    serving a clip after it is made private again (the origin check can't reach
    cached copies). Private clips stay client-only and uncached.
    """
    return "public, max-age=300" if clip.is_public else "private, no-store"


def _contains_regex(text: str) -> dict:
    """Case-insensitive substring matcher, with the needle treated literally."""
    return {"$regex": re.escape(text), "$options": "i"}


async def find_owned_clip(clip_id: str, user_id: str) -> Clip | None:
    """Return the clip if ``user_id`` owns it, else None (no raise).

    The non-raising sibling of :func:`get_owned_clip`, for callers that must
    handle an unknown/not-owned clip without aborting — e.g. batch processing
    (US-10.5), which records a per-clip failure and continues rather than failing
    the whole request.
    """
    oid = coerce_object_id(clip_id)
    clip = await Clip.get(oid) if oid is not None else None
    if clip is None or str(clip.user_id) != user_id:
        return None
    return clip


async def get_owned_clip(clip_id: str, user_id: str) -> Clip:
    """Return the clip if ``user_id`` owns it; 404 for unknown/malformed/not-owned ids."""
    clip = await find_owned_clip(clip_id, user_id)
    if clip is None:
        raise _clip_not_found()
    return clip


async def list_clips(
    user_id: str,
    *,
    workspace_id: str | None = None,
    search: str | None = None,
    style: str | None = None,
    bpm_min: int | None = None,
    bpm_max: int | None = None,
    key: str | None = None,
    model: str | None = None,
    sort: Literal["newest", "oldest"] = "newest",
    page: int = 1,
    per_page: int = 20,
) -> tuple[list[Clip], int]:
    """Return one page of the user's clips plus the total match count.

    Filters mirror the CLI's ``search_clips`` (US-4.2): ``style`` and ``search``
    are case-insensitive substring matches (``search`` over title *or* style
    tags), BPM is a closed range, ``key``/``model`` are exact. A ``workspace_id``
    filter is validated for ownership first and raises 404 like any other
    workspace access.
    """
    query: dict = {"user_id": PydanticObjectId(user_id), "$and": [workspace_service.LISTED_IN_LIBRARY]}
    if workspace_id is not None:
        workspace = await workspace_service.get_workspace(workspace_id, user_id)
        query["workspace_id"] = workspace.id
    if style is not None:
        query["style_tags"] = _contains_regex(style)
    if search is not None:
        needle = _contains_regex(search)
        query["$or"] = [{"title": needle}, {"style_tags": needle}]
    if bpm_min is not None or bpm_max is not None:
        bpm_range: dict = {}
        if bpm_min is not None:
            bpm_range["$gte"] = bpm_min
        if bpm_max is not None:
            bpm_range["$lte"] = bpm_max
        query["bpm"] = bpm_range
    if key is not None:
        query["key"] = key
    if model is not None:
        query["model"] = model

    total = await Clip.find(query).count()
    direction = -1 if sort == "newest" else 1
    # _id tiebreak keeps pagination stable when created_at values collide.
    items = (
        await Clip.find(query)
        .sort(("created_at", direction), ("_id", direction))
        .skip((page - 1) * per_page)
        .limit(per_page)
        .to_list()
    )
    return items, total


def _enforce_publish_guard(clip: Clip) -> None:
    """Reject going public until the clip is presentable (US-17.6).

    A public clip needs a real title and at least one style tag; publishing a
    half-finished clip by accident is the failure this guards against. Fail-closed
    with a 422 that names exactly what's missing so the UI can prompt for it.
    Unpublishing is never guarded (see ``update_clip_fields``).
    """
    missing: list[str] = []
    if not (clip.title and clip.title.strip()):
        missing.append("a title")
    if not clip.style_tags:
        missing.append("at least one style tag")
    if missing:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"Publishing requires {' and '.join(missing)}.",
        )


async def upload_clip(
    user_id: str,
    workspace_id: str,
    data: bytes,
    *,
    title: str | None = None,
    duration: float | None = None,
    bpm: int | None = None,
    key: str | None = None,
    style_tags: list[str] | None = None,
    model: str | None = None,
) -> Clip:
    """Store a clip pushed in from outside the platform (US-24.5, the VST3 plugin).

    The workspace is ownership-checked first, so a clip cannot be pushed into someone
    else's workspace — same 404-on-not-yours as every other workspace-scoped path. The
    format is sniffed from the bytes; ``generation_mode`` is recorded as ``"imported"``
    so a pushed clip stays distinguishable from a generated one in lineage.

    Raises HTTPException 413 when oversized and 415 when the body is not audio.
    """
    if not data:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="The uploaded file is empty.",
        )

    # Bounded like every other BPM input on the API (see generation.py, presets.py).
    # Without this a direct caller can persist bpm=-120 onto a Clip, and it then shows
    # up in every listing and in the plugin's browser.
    if bpm is not None and not (BPM_MIN <= bpm <= BPM_MAX):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=f"bpm must be between {BPM_MIN} and {BPM_MAX}.",
        )

    if duration is not None and duration <= 0:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="duration must be greater than zero.",
        )
    if len(data) > CLIP_UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail=f"Audio exceeds the maximum upload size of {CLIP_UPLOAD_MAX_BYTES} bytes.",
        )

    fmt = sniff_audio_format(data)
    if fmt is None:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail="Unsupported audio format. Upload a WAV, FLAC or MP3 file.",
        )

    # Ownership first: nothing is stored before we know the destination is the
    # caller's. Raises 404 for a workspace that is missing or not theirs.
    workspace = await workspace_service.get_workspace(workspace_id, user_id)

    clip_id = PydanticObjectId()
    clip = Clip(
        id=clip_id,
        user_id=PydanticObjectId(user_id),
        workspace_id=workspace.id,
        file_path=f"{user_id}/{workspace.id}/clips/{clip_id}.{fmt}",
        format=fmt,
        title=title,
        duration=duration,
        bpm=bpm,
        key=key,
        style_tags=list(style_tags or []),
        model=model,
        generation_mode="imported",
    )
    # US-27.1 (#531): an uploaded title or tag is displayed like a generated one, so it is screened too.
    clip.moderation_flags = await screening.enforce(*screening.clip_texts(clip), saving=True)

    storage = get_storage_backend()
    return await store_clip(storage, clip, data)


async def screened_update(clip: Clip, texts: list[str | None], fields: dict) -> dict:
    """The Mongo update that ``$set``s ``fields`` once ``texts`` pass screening (US-27.1, #531).

    For any path that changes what a clip shows the world. Screening everything a clip displays
    when it goes visible also catches text stored before screening existed or before a rule was
    added. Only a flag category the clip doesn't carry yet sends it back to the moderation queue.
    """
    flags = await screening.enforce(*texts, saving=True)
    new_flags = [flag for flag in flags if flag not in clip.moderation_flags]
    if not new_flags:
        return {"$set": fields}
    clip.moderation_flags = [*clip.moderation_flags, *new_flags]
    clip.moderation_reviewed_at = None
    return {
        "$set": {**fields, "moderation_reviewed_at": None},
        "$addToSet": {"moderation_flags": {"$each": new_flags}},
    }


async def screen_outgoing(clip: Clip | None, texts: dict[str, str | None]) -> None:
    """Screen text about to leave the platform with ``clip`` (#555): a release, a bundle, a SoundCloud upload.

    Blocked text is the usual 422. Flagged text goes out, and sends the source clip back to the moderation
    queue, since that is what a moderator acts on, with the label of each flagged text (#605): it may sit in
    a release or an upload the moderator's clip view never shows. A deleted source clip has nothing to flag.
    """
    if clip is None:
        await screening.enforce(*texts.values(), saving=True)
        return
    update = await screened_update(clip, list(texts.values()), {})
    if "$addToSet" in update:
        update["$addToSet"]["moderation_flag_sources"] = {"$each": await screening.flag_sources(texts)}
        await Clip.find_one({"_id": clip.id}).update(update)


def labelled_clip_texts(clip: Clip) -> dict[str, str | None]:
    """``screening.clip_texts`` with the label a moderator reads for each (#605)."""
    return dict(zip(("clip title", "clip style tags", "clip lyrics"), screening.clip_texts(clip)))


async def update_clip_fields(
    clip_id: str,
    user_id: str,
    *,
    title: str | None = None,
    is_public: bool | None = None,
    visibility: VisibilityState | None = None,
) -> Clip:
    """Apply the client-writable clip fields — title (rename) and/or visibility
    (US-20.7's three-state control, superseding US-17.6's ``is_public`` toggle).
    ``None`` leaves a field unchanged. A title supplied in the same call is
    applied before the publish guard runs, so a rename-and-publish request is
    validated against the new title.

    ``visibility`` is the source of truth; a legacy ``is_public`` bool is mapped
    onto it (True -> public, False -> private) when ``visibility`` itself is not
    given, so old callers/tests keep working unchanged.
    """
    clip = await get_owned_clip(clip_id, user_id)
    if title is not None:
        clip.title = title
    if visibility is None and is_public is not None:
        # A legacy is_public=False can't express UNLISTED, so it collapses an
        # unlisted clip to PRIVATE. That's intended: a caller old enough to send
        # the boolean has no unlisted concept, and PRIVATE is the safe (more
        # restrictive) resolution. Modern clients send `visibility` and skip this.
        visibility = VisibilityState.PUBLIC if is_public else VisibilityState.PRIVATE
    going_visible = visibility in (VisibilityState.PUBLIC, VisibilityState.UNLISTED)
    if going_visible:
        ensure_not_removed(clip)
    if visibility == VisibilityState.PUBLIC:
        _enforce_publish_guard(clip)
    if title is None and visibility is None:
        return clip

    fields: dict = {}
    if title is not None:
        fields["title"] = title
    if visibility is not None:
        clip.set_visibility(visibility)
        fields.update(visibility=clip.visibility, is_public=clip.is_public)
    # A new title is screened as it is saved; going visible screens everything the clip displays.
    update = await screened_update(clip, screening.clip_texts(clip) if going_visible else [title], fields)

    # Atomic, never a whole-document save(): that would undo a moderation action landing after the read.
    result = await Clip.find_one({"_id": clip.id, **({"removed_at": None} if going_visible else {})}).update(update)
    if not result.matched_count:
        ensure_not_removed(await get_owned_clip(clip_id, user_id))
    return clip


async def delete_clip(clip_id: str, user_id: str) -> None:
    """Delete the clip record and its stored audio (idempotent on the object).

    Also removes any extracted MIDI objects (US-10.2 ``midi_paths``), cover-art
    artifacts (US-13.1: the selected ``artwork_path`` plus every generated
    ``ArtworkOption`` and its image), and the DAW-export bundle (US-14.1), which
    live under their own storage keys rather than ``file_path`` and would
    otherwise be orphaned with the parent clip.

    Clips folded under it come back to the Library: a full song's sections, a song's stems (also any that a running
    stems job stores while it is being deleted), and a stem's siblings and own stems.
    """
    clip = await get_owned_clip(clip_id, user_id)
    song_id = clip.full_song_of or clip.id
    await Clip.find({"full_song_of": song_id}).update({"$set": {"full_song_of": None}})
    await Clip.find({"stems_of": {"$in": list({clip.stems_of or clip.id, clip.id})}}).update(
        {"$set": {"stems_of": None}}
    )
    storage = get_storage_backend()
    # delete() does file/network I/O via the sync backend; keep it off the
    # event loop. Storage goes first so a crash between the two steps leaves a
    # re-deletable record rather than an orphaned file.
    await asyncio.to_thread(storage.delete, clip.file_path)
    # MIDI cleanup is best-effort per key: one failing delete must not strand the
    # remaining objects or block the clip-record deletion (matches the defensive
    # cleanup in the extraction task handlers).
    for midi_key in (clip.midi_paths or {}).values():
        try:
            await asyncio.to_thread(storage.delete, midi_key)
        except Exception:  # pragma: no cover - cleanup is best-effort
            logger.warning("Failed to delete MIDI object %s while deleting clip %s", midi_key, clip.id)
    await _delete_artwork(storage, clip)
    # DAW-export bundle (US-14.1): the predictable per-clip ZIP the export worker
    # writes under its own key, orphaned otherwise. Best-effort and idempotent
    # (a never-exported clip has no object to remove), like the MIDI cleanup.
    export_key = daw_export_service.export_storage_path(clip.user_id, clip.workspace_id, clip.id)
    try:
        await asyncio.to_thread(storage.delete, export_key)
    except Exception:  # pragma: no cover - cleanup is best-effort
        logger.warning("Failed to delete DAW export object %s while deleting clip %s", export_key, clip.id)
    await clip.delete()
    await Clip.find({"stems_of": clip.id}).update({"$set": {"stems_of": None}})


async def _delete_artwork(storage, clip: Clip) -> None:
    """Best-effort removal of a clip's cover art and all generated options."""
    options = await ArtworkOption.find(ArtworkOption.clip_id == clip.id).to_list()
    # The selected artwork may be an upload (no ArtworkOption row), so delete it
    # explicitly too; options cover the generated batch. De-dup so a selected
    # option's object is not deleted twice.
    paths = {opt.storage_path for opt in options}
    if clip.artwork_path:
        paths.add(clip.artwork_path)
    for path in paths:
        try:
            await asyncio.to_thread(storage.delete, path)
        except Exception:  # pragma: no cover - cleanup is best-effort
            logger.warning("Failed to delete artwork object %s while deleting clip %s", path, clip.id)
    for opt in options:
        try:
            await opt.delete()
        except Exception:  # pragma: no cover - cleanup is best-effort
            logger.warning("Failed to delete artwork option %s while deleting clip %s", opt.id, clip.id)


async def get_lineage(
    clip_id: str,
    user_id: str,
    *,
    max_depth: int = MAX_LINEAGE_DEPTH,
) -> tuple[list[tuple[Clip, int]], bool]:
    """Return the clip's ancestry tree as ``(clip, depth)`` pairs, plus a
    ``truncated`` flag (US-10.6).

    The subject clip is depth 0; its ``parent_clip_ids`` are depth 1, their
    parents depth 2, and so on up to the original generation. Traversal walks the
    graph breadth-first, resolving one whole depth level per query
    (``In(Clip.id, …)``), so a 20-level chain costs ~20 indexed ``_id`` lookups
    rather than one round-trip per node.

    Ownership-scoped to ``user_id`` (matching CRUD): the subject 404s if not
    owned, and an ancestor owned by someone else (e.g. a public clip derived
    from) is simply absent from the tree rather than leaked. A ``visited`` set
    collapses diamond lineage (shared ancestors via multi-parent mashups) to a
    single node and guards against cycles. ``truncated`` is True when ancestors
    remain beyond ``max_depth``.
    """
    subject = await get_owned_clip(clip_id, user_id)
    owner = PydanticObjectId(user_id)

    nodes: list[tuple[Clip, int]] = [(subject, 0)]
    visited: set[PydanticObjectId] = {subject.id}
    frontier: set[PydanticObjectId] = {pid for pid in subject.parent_clip_ids if pid not in visited}

    truncated = False
    depth = 1
    while frontier:
        if depth > max_depth:
            # Ancestors still reachable past the cap — report it rather than
            # silently dropping them.
            truncated = True
            break
        level = await Clip.find(In(Clip.id, list(frontier)), Clip.user_id == owner).to_list()
        # Stable ordering keeps the response deterministic regardless of how the
        # database returns the batch (oldest first, then id as a tiebreak).
        level.sort(key=lambda c: (c.created_at, c.id))
        next_frontier: set[PydanticObjectId] = set()
        for clip in level:
            if clip.id in visited:
                continue
            visited.add(clip.id)
            nodes.append((clip, depth))
            next_frontier.update(pid for pid in clip.parent_clip_ids if pid not in visited)
        frontier = next_frontier
        depth += 1

    return nodes, truncated


MAX_FULL_SONG_STEPS = 50
#: Every attempt a build made, rejected ones too, at one credit each: far above any real build, still a bounded query.
MAX_FULL_SONG_STEP_IDS = 500


def _not_a_step() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        detail="Only the sections this full song was built from can be folded under it.",
    )


async def fold_full_song_steps(final_id: str, user_id: str, *, seed_id: str, step_ids: list[str]) -> int:
    """Fold a finished Get Full Song build's section clips under its song; returns how many were folded.

    The wizard extends once per section, so its song is the last of a chain of extends from the seed. A step must be
    one of the owner's extends on that chain between the seed and the song: the accepted sections. A rejected attempt
    branches off the chain, and the song's history (which walks parents) can't reach it, so it stays listed. The song's
    own later edits branch from the song itself, so they can't be folded either.
    """
    final = await get_owned_clip(final_id, user_id)
    seed = await get_owned_clip(seed_id, user_id)
    owner = PydanticObjectId(user_id)

    chain: set[PydanticObjectId] = set()
    current = final
    for _ in range(MAX_FULL_SONG_STEPS):
        if len(current.parent_clip_ids) != 1:
            raise _not_a_step()
        parent_id = current.parent_clip_ids[0]
        if parent_id == seed.id:
            break
        parent = await Clip.get(parent_id)
        if parent is None or parent.user_id != owner:
            raise _not_a_step()
        chain.add(parent.id)
        current = parent
    else:
        raise _not_a_step()

    oids = {coerce_object_id(step_id) for step_id in step_ids}
    if None in oids:
        raise _clip_not_found()
    steps = await Clip.find(In(Clip.id, list(oids)), Clip.user_id == owner).to_list()
    if len(steps) != len(oids):
        raise _clip_not_found()
    for step in steps:
        if step.id not in chain or step.generation_mode != "extend":
            raise _not_a_step()

    result = await Clip.find(In(Clip.id, list(oids))).update({"$set": {"full_song_of": final.id}})
    return result.modified_count


async def get_children(clip_id: str, user_id: str) -> tuple[Clip, list[Clip]]:
    """Return the clip plus the clips directly derived from it (US-10.6).

    A child is any owned clip that lists ``clip_id`` among its
    ``parent_clip_ids`` — covers single-source ops (extend/cover/remix/stems/…)
    and multi-source mashups alike. Owner-scoped like the rest of clip CRUD;
    newest-first for a stable, useful order.

    Returns the full child set unpaginated: a clip's direct children are bounded
    by how many times the user has derived from it. If a frequently-sampled clip
    ever makes this unbounded, add pagination here (mirroring ``list_clips``).
    """
    clip = await get_owned_clip(clip_id, user_id)
    children = (
        await Clip.find(
            In(Clip.parent_clip_ids, [clip.id]),
            Clip.user_id == PydanticObjectId(user_id),
        )
        .sort(("created_at", -1), ("_id", -1))
        .to_list()
    )
    return clip, children
