"""Plays, likes and shares of public clips, and the staff picks (#656).

Owner decisions (2026-11-01): a play counts after 30 s of listening (the client reports it then), once per listener
per clip per clock hour (UTC); a like is signed-in only, one per user, undoable; a share is a Share click or link
copy, once per user per clip per UTC calendar day. The unique index on :class:`ClipEngagement` enforces each "once": an insert that succeeds is
one more count, and the clip's counter moves only then.
"""

from datetime import datetime, timezone

from beanie import PydanticObjectId
from fastapi import HTTPException, status
from pymongo.errors import DuplicateKeyError

from ..models import Clip, ClipEngagement, EngagementKind, Job, ModerationLogEntry
from .clips import public_clip_filter
from .common import coerce_object_id

_COUNTER: dict[EngagementKind, str] = {"play": "play_count", "like": "like_count", "share": "share_count"}
_BUCKET_FORMAT: dict[EngagementKind, str] = {"play": "%Y-%m-%dT%H", "share": "%Y-%m-%d", "like": ""}


async def _public_clip_id(clip_id: str) -> PydanticObjectId:
    oid = coerce_object_id(clip_id)
    if oid is None or not await Clip.find_one({"_id": oid, **await public_clip_filter()}):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clip not found.")
    return oid


async def _count_once(clip_id: PydanticObjectId, kind: EngagementKind, actor: str) -> bool:
    bucket = datetime.now(timezone.utc).strftime(_BUCKET_FORMAT[kind])
    try:
        await ClipEngagement(clip_id=clip_id, kind=kind, actor=actor, bucket=bucket).insert()
    except DuplicateKeyError:
        return False
    await Clip.find({"_id": clip_id}).update({"$inc": {_COUNTER[kind]: 1}})
    return True


async def record_play(clip_id: str, actor: str) -> bool:
    """Count a play of a public clip; False when this listener's play this hour already counted."""
    return await _count_once(await _public_clip_id(clip_id), "play", actor)


async def record_share(clip_id: str, actor: str) -> bool:
    """Count a share of a public clip; False when this user's share today already counted."""
    return await _count_once(await _public_clip_id(clip_id), "share", actor)


async def set_like(clip_id: str, user_id: str, liked: bool) -> int:
    """Like a public clip, or undo a like on any clip, for ``user_id``; return its like count. Repeating either is a
    no-op. Undoing doesn't need the clip to still be public: a like must not get stuck when it leaves the pool."""
    if liked:
        oid = await _public_clip_id(clip_id)
        await _count_once(oid, "like", user_id)
    else:
        oid = coerce_object_id(clip_id)
        if oid is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clip not found.")
        removed = await ClipEngagement.get_pymongo_collection().delete_one(
            {"clip_id": oid, "kind": "like", "actor": user_id, "bucket": ""}
        )
        if removed.deleted_count:
            await Clip.find({"_id": oid}).update({"$inc": {"like_count": -1}})
    clip = await Clip.get(oid)
    # An unlike's -1 can land before its like's +1, briefly; never report that.
    return max(0, clip.like_count) if clip else 0


async def liked_clip_ids(user_id: str | None, clip_ids: list[PydanticObjectId]) -> set[str]:
    """Which of ``clip_ids`` ``user_id`` has liked, for one page of cards."""
    if not user_id or not clip_ids:
        return set()
    rows = ClipEngagement.get_pymongo_collection().find(
        {"clip_id": {"$in": clip_ids}, "kind": "like", "actor": user_id, "bucket": ""}, {"clip_id": 1}
    )
    return {str(row["clip_id"]) async for row in rows}


async def get_clip(clip_id: str) -> Clip:
    """Any clip by id, for an admin; 404 when unknown."""
    oid = coerce_object_id(clip_id)
    clip = await Clip.get(oid) if oid else None
    if clip is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clip not found.")
    return clip


#: The longest prompt shown beside a pick. Shorter than a generation prompt may be, so a suggestion is cut to fit.
STAFF_PICK_PROMPT_MAX = 500


async def own_prompt(clip: Clip, admin_id: str) -> str | None:
    """The prompt that made ``clip``, for the admin who made it; None for anyone else's song (#802)."""
    if str(clip.user_id) != admin_id:
        return None
    job = await Job.find_one({"user_id": clip.user_id, "result.clip_ids": str(clip.id)})
    return ((job.input_params.get("prompt") or "")[:STAFF_PICK_PROMPT_MAX] or None) if job else None


async def set_staff_pick(clip_id: str, picked: bool, actor_id: str, prompt: str | None = None) -> datetime | None:
    """Mark or unmark a clip as a staff pick, logged like every admin action; return its pick date (None when
    unmarked). ``prompt`` is shown beside the pick on the landing page (#802). 404 for an unknown clip."""
    oid = coerce_object_id(clip_id)
    picked_at = datetime.now(timezone.utc) if picked else None
    fields = {"staff_picked_at": picked_at, "staff_pick_prompt": prompt if picked else None}
    result = await Clip.find({"_id": oid}).update({"$set": fields}) if oid else None
    if result is None or not result.matched_count:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Clip not found.")
    await ModerationLogEntry(
        actor_id=PydanticObjectId(actor_id),
        action="staff_pick" if picked else "staff_unpick",
        target_type="clip",
        target_id=str(oid),
    ).insert()
    return picked_at


async def backfill_counters() -> int:
    """Give clips written before #656 zeroed counters, so the play-count keyset compares numbers; return how many.

    shortcut: scans clips missing the field on every startup; drop it once every deployment has run it.
    """
    result = await Clip.get_pymongo_collection().update_many(
        {"play_count": {"$exists": False}}, {"$set": {"play_count": 0, "like_count": 0, "share_count": 0}}
    )
    return result.modified_count
