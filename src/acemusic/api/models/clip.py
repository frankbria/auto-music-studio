"""Clip document model (US-8.2).

Fields mirror the CLI's :class:`acemusic.models.Clip` so the API and CLI share a
consistent clip shape as the platform migrates from SQLite to MongoDB.
"""

from datetime import datetime
from typing import Any

from beanie import Document, PydanticObjectId
from pydantic import Field, model_validator
from pymongo import ASCENDING, DESCENDING, TEXT, IndexModel

from .common import utcnow
from .distribution import VisibilityState


class Clip(Document):
    """A generated or imported audio clip with its metadata and lineage."""

    workspace_id: PydanticObjectId
    user_id: PydanticObjectId
    file_path: str
    title: str | None = None
    format: str | None = None
    duration: float | None = None
    bpm: int | None = None
    key: str | None = None
    style_tags: list[str] = Field(default_factory=list)
    lyrics: str | None = None
    #: US-27.1: screening categories this clip's request was flagged for (borderline, allowed).
    moderation_flags: list[str] = Field(default_factory=list)
    #: #605: where an outgoing flag came from, e.g. "self-harm (release credits)", text a moderator's clip view
    #: never shows. Cleared when the clip is reviewed.
    moderation_flag_sources: list[str] = Field(default_factory=list)
    #: US-27.3: when an admin last cleared this clip from the queue; flags before it are reviewed.
    moderation_reviewed_at: datetime | None = None
    #: US-27.3: an admin kept the clip up but labelled it for listeners.
    content_warning: bool = False
    #: #543: when the latest flag landed, so the owner's Library can tell a re-flag from the flag it appealed.
    flagged_at: datetime | None = None
    #: US-27.3: taken down by moderation. Forced private, and the owner cannot make it public again.
    removed_at: datetime | None = None
    # The owner's ban stamp while they are banned, so public listings exclude their clips without reading every
    # banned id (#655). Set and cleared by the ban and unban, matched on the stamp.
    owner_banned_at: datetime | None = None
    #: #581: what a ban's sweep took this clip down from, so lifting the ban restores it.
    visibility_before_ban: VisibilityState | None = None
    vocal_language: str | None = None
    model: str | None = None
    seed: int | None = None
    inference_steps: int | None = None
    parent_clip_ids: list[PydanticObjectId] = Field(default_factory=list)
    #: A section a Get Full Song build made on the way to its finished song: that song's id. Every clip list leaves
    #: it out, so one full song is one song; its song page and the finished song's history still reach it.
    full_song_of: PydanticObjectId | None = None
    #: A stem: the song it was separated from. Every clip list leaves it out, like ``full_song_of``; the song's Stems
    #: dialog and the stem's own page still reach it.
    stems_of: PydanticObjectId | None = None
    #: A stem's part ("vocals", "drums", "bass" or "other"), now that its title carries the song's name.
    stem_label: str | None = None
    generation_mode: str | None = None
    # The request parameters that produced this clip (US-10.3 iterative
    # generation), stored verbatim so an operation can be reproduced from its
    # output. None for clips created before US-10.3 or by non-iterative paths.
    generation_params: dict | None = None
    # Extracted MIDI artifacts (US-10.2), keyed label -> storage key. MIDI files
    # are not clips, so the parent clip records them here; this is the cache and
    # retrieval source (the storage backend offers no list/exists). None until a
    # MIDI extraction job completes for this clip.
    midi_paths: dict[str, str] | None = None
    # Storage key of the selected/uploaded cover art (US-13.1). None until the
    # owner selects a generated option or uploads custom artwork; the binary is
    # served via ``GET /clips/{id}/artwork`` (file_path stays internal, like audio).
    artwork_path: str | None = None
    #: SHA-256 of the stored audio, kept for songs made with ACE Music, whose songs may not be used to train a voice:
    #: voice training refuses an upload that is an exact copy of one.
    content_sha256: str | None = None
    #: Every SoundCloud track uploaded from this clip, with or without a release, so a takedown can un-share it (#569).
    soundcloud_track_ids: list[str] = Field(default_factory=list)
    #: #619: tracks that went out with a cover moderation since dropped. They can't be shared again until the owner
    #: has picked a new cover and the re-share has replaced the track's artwork.
    soundcloud_stale_artwork_track_ids: list[str] = Field(default_factory=list)
    # #656: engagement counters, moved only by $inc from services/engagement (never a whole-document save).
    play_count: int = 0
    like_count: int = 0
    share_count: int = 0
    #: #656: an admin's staff pick; Explore lists picks newest first.
    staff_picked_at: datetime | None = None
    #: #802: the prompt an admin chose to show beside the pick, which also puts it on the landing page. Typed or confirmed by the admin,
    #: never copied from a job on its own, so nobody's prompt is published unasked.
    staff_pick_prompt: str | None = None
    # International Standard Recording Code (US-13.4). Identifies this *recording*;
    # minted (or reused) when the clip is first packaged into a release and shared
    # with that release. Globally unique via the partial index below — a recording
    # gets exactly one ISRC, never reused — while clips without one stay None.
    isrc: str | None = None
    # US-20.7: visibility is the source of truth (private/unlisted/public).
    visibility: VisibilityState = VisibilityState.PRIVATE
    # ponytail: is_public is a stored denormalization synced from `visibility`
    # (see the validators below) purely so existing Mongo queries filtering on
    # {"is_public": True} keep matching without a data migration. Never set it
    # directly — set `visibility` instead.
    is_public: bool = False  # documents predating US-9.3 load as private
    created_at: datetime = Field(default_factory=utcnow)

    @model_validator(mode="before")
    @classmethod
    def _backfill_visibility_from_legacy_is_public(cls, data: Any) -> Any:
        # Documents written before US-20.7 have is_public but no visibility key
        # at all; without this they'd silently load as PRIVATE (the field
        # default) and a legacy public clip would regress to private.
        if isinstance(data, dict) and "visibility" not in data and "is_public" in data:
            data = dict(data)
            data["visibility"] = VisibilityState.PUBLIC if data["is_public"] else VisibilityState.PRIVATE
        return data

    @model_validator(mode="after")
    def _sync_is_public(self) -> "Clip":
        # Keeps the invariant on construction and on load (Beanie re-validates
        # query results). It does NOT fire on plain attribute assignment
        # (validate_assignment is False on beanie.Document), so writers must not
        # assign `visibility` directly — use `set_visibility` below.
        self.is_public = self.visibility == VisibilityState.PUBLIC
        return self

    def set_visibility(self, visibility: VisibilityState) -> None:
        # The only correct way to change visibility on an existing document.
        # Setting the field alone would leave the `is_public` denormalization
        # stale in stored BSON (the after-validator doesn't run on assignment),
        # which would leak unlisted/private clips into `{"is_public": True}`
        # server-side queries (search/explore/similar). Set both together.
        self.visibility = visibility
        self.is_public = visibility == VisibilityState.PUBLIC

    class Settings:
        name = "clips"
        indexes = [
            # Compound index serves the common "clips in a workspace, newest
            # first" query entirely from the index; its workspace_id prefix also
            # covers plain workspace_id lookups (US-8.2 AC).
            IndexModel([("workspace_id", ASCENDING), ("created_at", DESCENDING)]),
            IndexModel([("user_id", ASCENDING)]),
            IndexModel([("created_at", DESCENDING)]),
            # Multikey index over the parent list powers the children lookup
            # ("clips derived from this clip", US-10.6) without a collection scan.
            IndexModel([("parent_clip_ids", ASCENDING)]),
            # The moderation queue's "clips with automated flags" read (US-27.3).
            IndexModel([("moderation_flags", ASCENDING)]),
            # Voice training's check for an uploaded copy of an ACE Music song; only those clips carry a hash.
            IndexModel(
                [("content_sha256", ASCENDING)], partialFilterExpression={"content_sha256": {"$type": "string"}}
            ),
            # The public discovery pool, newest first with the keyset tiebreak (#651).
            IndexModel([("is_public", ASCENDING), ("created_at", DESCENDING), ("_id", DESCENDING)]),
            # Charts and Most Popular (#656): all-time plays, keyset-paged.
            IndexModel([("is_public", ASCENDING), ("play_count", DESCENDING), ("_id", DESCENDING)]),
            IndexModel(
                [("staff_picked_at", DESCENDING), ("_id", DESCENDING)],
                partialFilterExpression={"staff_picked_at": {"$type": "date"}},
            ),
            # Public text search (#655): whole words, stemmed (English), weighted as the old client-side ranking.
            IndexModel(
                [("title", TEXT), ("style_tags", TEXT), ("lyrics", TEXT)],
                weights={"title": 5, "style_tags": 2, "lyrics": 1},
                name="clip_text_search",
            ),
            # One ISRC per recording (US-13.4). Partial filter excludes the many
            # clips with no code so they don't collide on null.
            IndexModel(
                [("isrc", ASCENDING)],
                unique=True,
                partialFilterExpression={"isrc": {"$type": "string"}},
            ),
        ]
