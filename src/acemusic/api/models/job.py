"""Job document model (US-8.2).

Tracks async generation/processing tasks. The status lifecycle matches the
job-queue contract used by the Generation API (US-9.2):
``queued -> processing -> completed | failed``.
"""

from datetime import datetime
from enum import Enum
from typing import Literal

from beanie import Document, Insert, PydanticObjectId, before_event
from pydantic import Field
from pymongo import ASCENDING, DESCENDING, IndexModel

from ..services.tiers import ENTERPRISE, normalise
from .common import utcnow
from .user import User


class JobStatus(str, Enum):
    QUEUED = "queued"
    PROCESSING = "processing"
    COMPLETED = "completed"
    FAILED = "failed"


class Job(Document):
    """An async task record (generation, edit, export, …)."""

    user_id: PydanticObjectId
    workspace_id: PydanticObjectId
    job_type: str
    # Resolved compute target for this job (US-11.1): "local" or "remote", set by
    # the routing engine at enqueue time. None for jobs created before routing
    # existed or by paths that do not route (e.g. edits/exports). Constrained to
    # lock the document/API contract — only the routing engine writes it.
    compute_target: Literal["local", "remote", "ace", "modal"] | None = None
    status: JobStatus = JobStatus.QUEUED
    input_params: dict = Field(default_factory=dict)
    result: dict | None = None
    #: Credits of the charge this job has already delivered, which a failure refund keeps: a DAW pack that made a
    #: song's stems (stored, the song's to keep) and then failed refunds only the rest of its price.
    kept_credits: float = 0.0
    #: ACE Music's task id for each song of an ACE request, saved as soon as ACE accepts it, so a job requeued after
    #: a restart goes on polling those tasks instead of submitting (and paying for) them again.
    provider_task_ids: list[str] = Field(default_factory=list)
    #: Modal's call id for a song made there, saved as soon as Modal accepts it, so a job requeued after a restart
    #: goes on reading that call instead of starting (and paying for) another.
    modal_call_id: str | None = None
    #: Set when a song moved to Modal because RunPod couldn't take it: where it came from, and when. The daily cap
    #: counts moves by ``failover_at``.
    failover_from: str | None = None
    failover_at: datetime | None = None
    #: The clip each ACE task's song is stored as (``{"task_id", "clip_id"}``), saved before the clip is, so a job
    #: requeued after a crash reuses that clip, or stores the song under the same id, instead of storing it twice.
    provider_clips: list[dict[str, str]] = Field(default_factory=list)
    #: What the musician is told when the job fails (#339): guidance, never an exception's text.
    error: str | None = None
    #: The failure's own text, for operators and the log; never sent to the job's owner (#339).
    error_detail: str | None = None
    # Human-readable progress for long, multi-step jobs (US-10.4 full-song writes
    # "Processing section N of M" per section). None for single-step jobs.
    progress: str | None = None
    # Structured provider-side progress for jobs tracked against an external
    # renderer (US-22.1 video writes {"state", "progress", "eta_seconds"}).
    # Additive and optional so the platform-wide 4-state ``status`` lifecycle
    # (and the processor's claim query) stays untouched; the feature's own
    # status endpoint maps this onto its richer vocabulary.
    progress_detail: dict | None = None
    created_at: datetime = Field(default_factory=utcnow)
    #: #695: Enterprise accounts' jobs are claimed first; set from the owner's tier when the job is created.
    priority: int = 0
    started_at: datetime | None = None
    # Stamped on claim and re-stamped periodically by the worker running the job
    # (#427). The startup stale sweep keys on this, not ``started_at``, so a job
    # is "stale" when its worker stopped reporting — not when it has merely run
    # for a long time. None for jobs claimed before the field existed.
    heartbeat_at: datetime | None = None
    completed_at: datetime | None = None

    class Settings:
        name = "jobs"
        indexes = [
            IndexModel([("user_id", ASCENDING)]),
            # Serves the processor's claim/requeue queries (US-9.2): filter by
            # (status, job_type) and sort by created_at, so a worker claims the
            # oldest queued job from the index rather than scanning the
            # collection. The (status) prefix also covers plain status lookups.
            IndexModel([("status", ASCENDING), ("job_type", ASCENDING), ("created_at", ASCENDING)]),
            # The claim's order since #695: Enterprise first, then oldest first.
            IndexModel(
                [("status", ASCENDING), ("job_type", ASCENDING), ("priority", DESCENDING), ("created_at", ASCENDING)]
            ),
        ]

    @before_event(Insert)
    async def _prioritise(self) -> None:
        """Every job, however it is created, takes its priority from its owner's tier at queue time."""
        owner = await User.get(self.user_id)
        self.priority = 1 if owner is not None and normalise(owner.subscription_tier) == ENTERPRISE else 0
