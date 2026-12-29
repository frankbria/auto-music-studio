"""Admin-only platform settings (US-27.1) and moderation (US-27.2, US-27.3).

``GET/PUT /admin/screening-rules`` read and replace the live content-screening rules; ``PATCH`` changes
only the fields sent.
A save applies to the next generation request — no deploy, no restart.
``GET /admin/moderation/reports`` lists listener reports, newest first.
``GET /admin/moderation/queue`` groups open reports and automated flags per clip, and lists
flagged videos, artwork and voice models (#539); ``POST /admin/moderation/clips``, ``/content``
and ``/users`` act on them in bulk, and every action
(including a screening-rules save) is recorded in ``GET /admin/moderation/log``. The queue and
the log are paged by keyset cursor (#540); the queue sorts and filters on the server.
``GET /admin/moderation/appeals`` is the creators' appeals queue (US-27.4); ``POST
/admin/moderation/appeals/{id}`` upholds, reverses or asks for more information.
"""

import logging
from collections.abc import Awaitable
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator

from ..auth.dependencies import CurrentUser, get_settings, require_admin
from ..models import ReportCategory
from ..models.screening import ScreeningRules
from ..services import (
    appeals as appeal_service,
    engagement,
    feature_flags,
    moderation,
    reports as report_service,
    screening,
    signup_source,
)
from ..settings import ApiSettings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"], dependencies=[Depends(require_admin)])


@router.get("/screening-rules", response_model=ScreeningRules)
async def get_screening_rules() -> ScreeningRules:
    return await screening.get_rules()


async def _save_rules(rules: ScreeningRules, current: CurrentUser, fields: set[str] | None = None) -> ScreeningRules:
    # Checked here, not in the model, so a term stored before this check can never fail every read (#561).
    # Only the fields being written: a stored term a PATCH leaves alone must not block it.
    sent = ScreeningRules.model_fields.keys() if fields is None else fields
    rule_terms = [r.term for r in rules.rules] if "rules" in sent else []
    for term in [*rule_terms, *(rules.allow_terms if "allow_terms" in sent else [])]:
        if screening.has_invisible(term):
            raise HTTPException(
                status_code=422,
                detail=f"The term {term!r} contains an invisible character, which would join the words around it.",
            )
    before, saved = await screening.swap_rules(rules, fields)
    await moderation.log_screening_rules_update(current.user_id, before.model_dump(), saved.model_dump())
    return saved


@router.put("/screening-rules", response_model=ScreeningRules)
async def put_screening_rules(rules: ScreeningRules, current: CurrentUser = Depends(require_admin)) -> ScreeningRules:
    return await _save_rules(rules, current)


@router.patch("/screening-rules", response_model=ScreeningRules)
async def patch_screening_rules(
    changes: dict[str, Any], current: CurrentUser = Depends(require_admin)
) -> ScreeningRules:
    """Change only the fields sent, so toggling ``fold_leetspeak`` can't reset the rest (#561)."""
    # A misspelt field would otherwise be ignored, and the admin left believing a safety switch is on.
    unknown = sorted(changes.keys() - ScreeningRules.model_fields.keys())
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown screening-rules fields: {', '.join(unknown)}.")
    before = await screening.get_rules()
    try:
        rules = ScreeningRules.model_validate({**before.model_dump(), **changes})
    except ValidationError as exc:
        errors = exc.errors(include_context=False)
        raise RequestValidationError([{**e, "loc": ("body", *e["loc"])} for e in errors]) from exc
    return await _save_rules(rules, current, set(changes))


class ReportEntry(BaseModel):
    id: str
    clip_id: str
    reporter_id: str
    category: ReportCategory
    details: str | None
    created_at: datetime


class ModerationQueueResponse(BaseModel):
    reports: list[ReportEntry]


@router.get("/moderation/reports", response_model=ModerationQueueResponse)
async def get_moderation_reports(
    limit: int = Query(default=100, ge=1, le=report_service.MAX_QUEUE_LIMIT),
) -> ModerationQueueResponse:
    reports = await report_service.list_reports(limit)
    return ModerationQueueResponse(
        reports=[
            ReportEntry(
                id=str(r.id),
                clip_id=str(r.clip_id),
                reporter_id=str(r.reporter_id),
                category=r.category,
                details=r.details,
                created_at=r.created_at,
            )
            for r in reports
        ]
    )


class ModerationQueueItemsResponse(BaseModel):
    items: list[moderation.QueueItem]
    next_cursor: str | None


@router.get("/moderation/queue", response_model=ModerationQueueItemsResponse)
async def get_moderation_queue(
    sort: moderation.QueueSort = "reports",
    source: Literal["all"] | moderation.QueueSource = "all",
    category: Literal["all"] | ReportCategory = "all",
    limit: int = Query(default=100, ge=1, le=moderation.MAX_QUEUE_LIMIT),
    cursor: str | None = None,
) -> ModerationQueueItemsResponse:
    items, next_cursor = await moderation.get_queue(sort, source, category, limit, cursor)
    return ModerationQueueItemsResponse(items=items, next_cursor=next_cursor)


MAX_BATCH = 100
Reason = Annotated[str | None, Field(max_length=1000)]


class ClipActionRequest(BaseModel):
    action: moderation.ClipAction
    clip_ids: list[str] = Field(min_length=1, max_length=MAX_BATCH)
    reason: Reason = None


class ClipActionResult(moderation.ActionResult):
    clip_id: str


class ClipActionResponse(BaseModel):
    results: list[ClipActionResult]


async def _isolated(action: Awaitable[moderation.ActionResult]) -> moderation.ActionResult:
    """One target's unexpected error becomes that target's result, so the rest of a bulk action still runs (#569)."""
    try:
        return await action
    except Exception:
        logger.exception("A moderation action failed on one target")
        return moderation.ActionResult(ok=False, detail="This action hit an unexpected error. Try it again.")


@router.post("/moderation/clips", response_model=ClipActionResponse)
async def moderate_clips(body: ClipActionRequest, current: CurrentUser = Depends(require_admin)) -> ClipActionResponse:
    results = []
    for clip_id in body.clip_ids:
        outcome = await _isolated(moderation.act_on_clip(current.user_id, body.action, clip_id, body.reason))
        results.append(ClipActionResult(clip_id=clip_id, **outcome.model_dump()))
    return ClipActionResponse(results=results)


class ContentActionRequest(BaseModel):
    target_type: moderation.ContentType
    action: moderation.ContentAction
    ids: list[str] = Field(min_length=1, max_length=MAX_BATCH)
    reason: Reason = None

    @model_validator(mode="after")
    def _action_fits_type(self) -> "ContentActionRequest":
        allowed = moderation.CONTENT_ACTIONS[self.target_type]
        if self.action not in allowed:
            raise ValueError(f"A {self.target_type} takes only: {', '.join(allowed)}.")
        return self


class ContentActionResult(moderation.ActionResult):
    id: str


class ContentActionResponse(BaseModel):
    results: list[ContentActionResult]


@router.post("/moderation/content", response_model=ContentActionResponse)
async def moderate_content(
    body: ContentActionRequest, current: CurrentUser = Depends(require_admin)
) -> ContentActionResponse:
    results = []
    for target_id in body.ids:
        outcome = await _isolated(
            moderation.act_on_content(current.user_id, body.target_type, body.action, target_id, body.reason)
        )
        results.append(ContentActionResult(id=target_id, **outcome.model_dump()))
    return ContentActionResponse(results=results)


class UserActionRequest(BaseModel):
    action: moderation.UserAction
    user_ids: list[str] = Field(min_length=1, max_length=MAX_BATCH)
    reason: Reason = None


class UserActionResult(moderation.ActionResult):
    user_id: str


class UserActionResponse(BaseModel):
    results: list[UserActionResult]


@router.post("/moderation/users", response_model=UserActionResponse)
async def moderate_users(
    body: UserActionRequest,
    current: CurrentUser = Depends(require_admin),
) -> UserActionResponse:
    results = []
    for user_id in body.user_ids:
        outcome = await _isolated(moderation.act_on_user(current.user_id, body.action, user_id, body.reason))
        results.append(UserActionResult(user_id=user_id, **outcome.model_dump()))
    return UserActionResponse(results=results)


class ModerationLogResponse(BaseModel):
    entries: list[moderation.LogItem]
    next_cursor: str | None


@router.get("/moderation/log", response_model=ModerationLogResponse)
async def get_moderation_log(
    limit: int = Query(default=100, ge=1, le=moderation.MAX_LOG_LIMIT),
    cursor: str | None = None,
) -> ModerationLogResponse:
    entries, next_cursor = await moderation.list_log(limit, cursor)
    return ModerationLogResponse(entries=entries, next_cursor=next_cursor)


class AppealQueueResponse(BaseModel):
    appeals: list[appeal_service.AppealQueueItem]
    next_cursor: str | None


@router.get("/moderation/appeals", response_model=AppealQueueResponse)
async def get_appeals(
    status: appeal_service.QueueFilter = "open",
    limit: int = Query(default=100, ge=1, le=appeal_service.MAX_APPEALS),
    cursor: str | None = None,
) -> AppealQueueResponse:
    appeals, next_cursor = await appeal_service.list_queue(status, limit, cursor)
    return AppealQueueResponse(appeals=appeals, next_cursor=next_cursor)


class AppealDecisionRequest(BaseModel):
    decision: appeal_service.AppealDecision
    note: Reason = None

    @model_validator(mode="after")
    def _question_for_request_info(self) -> "AppealDecisionRequest":
        self.note = (self.note or "").strip() or None
        if self.decision == "request_info" and self.note is None:
            raise ValueError("Say what information the creator should send.")
        return self


@router.post("/moderation/appeals/{appeal_id}", response_model=appeal_service.AppealView)
async def decide_appeal(
    appeal_id: str,
    body: AppealDecisionRequest,
    current: CurrentUser = Depends(require_admin),
    settings: ApiSettings = Depends(get_settings),
) -> appeal_service.AppealView:
    return appeal_service.AppealView.of(
        await appeal_service.decide(current.user_id, appeal_id, body.decision, body.note, settings)
    )


class StaffPickResponse(BaseModel):
    staff_picked_at: datetime | None


class StaffPickRequest(BaseModel):
    # #802: shown beside the pick on the landing page.
    prompt: (
        Annotated[str, StringConstraints(strip_whitespace=True, max_length=engagement.STAFF_PICK_PROMPT_MAX)] | None
    ) = None


@router.put("/clips/{clip_id}/staff-pick", response_model=StaffPickResponse)
async def pick_clip(
    clip_id: str, body: StaffPickRequest | None = None, current: CurrentUser = Depends(require_admin)
) -> StaffPickResponse:
    """Mark a clip as a staff pick (#656); Explore and the landing page list public picks newest first. Picking again
    re-dates it and replaces its prompt."""
    prompt = (body.prompt or None) if body else None
    await screening.enforce(prompt, saving=True)
    return StaffPickResponse(staff_picked_at=await engagement.set_staff_pick(clip_id, True, current.user_id, prompt))


@router.delete("/clips/{clip_id}/staff-pick", response_model=StaffPickResponse)
async def unpick_clip(clip_id: str, current: CurrentUser = Depends(require_admin)) -> StaffPickResponse:
    """Take a clip off the staff picks (#656)."""
    return StaffPickResponse(staff_picked_at=await engagement.set_staff_pick(clip_id, False, current.user_id))


class ClipEngagementResponse(BaseModel):
    """Every count of a clip, shares included: those are admin-only (#656)."""

    play_count: int
    like_count: int
    share_count: int
    staff_picked_at: datetime | None
    #: #802: the prompt shown beside the pick, else the admin's own prompt for this song, to start from.
    staff_pick_prompt: str | None


@router.get("/clips/{clip_id}/engagement", response_model=ClipEngagementResponse)
async def clip_engagement(clip_id: str, current: CurrentUser = Depends(require_admin)) -> ClipEngagementResponse:
    clip = await engagement.get_clip(clip_id)
    return ClipEngagementResponse(
        play_count=clip.play_count,
        like_count=clip.like_count,
        share_count=clip.share_count,
        staff_picked_at=clip.staff_picked_at,
        staff_pick_prompt=(
            clip.staff_pick_prompt if clip.staff_picked_at else await engagement.own_prompt(clip, current.user_id)
        ),
    )


class RateLimitRejection(BaseModel):
    at: datetime
    user_id: str
    tier: str
    kind: str


class RateLimitsResponse(BaseModel):
    """Per-minute limits by kind and plan, and the most recent requests turned away (#341), newest first."""

    limits: dict[str, dict[str, int]]
    recent_rejections: list[RateLimitRejection]


@router.get("/rate-limits", response_model=RateLimitsResponse)
async def rate_limits(request: Request) -> RateLimitsResponse:
    limits = request.app.state.user_limits
    return RateLimitsResponse(
        limits=limits.limits,
        recent_rejections=[
            RateLimitRejection(
                at=datetime.fromtimestamp(r.at, timezone.utc), user_id=r.user_id, tier=r.tier, kind=r.kind
            )
            for r in reversed(limits.rejections)
        ],
    )


class FlagUser(BaseModel):
    id: str
    email: str | None


class FeatureFlag(BaseModel):
    key: str
    name: str
    stage: Literal["alpha", "beta"]
    enabled_for_everyone: bool
    users: list[FlagUser]


class FeatureFlagsResponse(BaseModel):
    """Each experimental feature's rollout (#342): on for everyone, or only for the users granted it."""

    flags: list[FeatureFlag]


class EveryoneRollout(BaseModel):
    enabled: bool


@router.get("/feature-flags", response_model=FeatureFlagsResponse)
async def feature_flag_overview() -> FeatureFlagsResponse:
    return FeatureFlagsResponse(flags=await feature_flags.admin_overview())


@router.put("/feature-flags/{key}", response_model=FeatureFlagsResponse)
async def roll_out_to_everyone(
    key: str, body: EveryoneRollout, current: CurrentUser = Depends(require_admin)
) -> FeatureFlagsResponse:
    await feature_flags.set_everyone(current.user_id, key, body.enabled)
    return FeatureFlagsResponse(flags=await feature_flags.admin_overview())


@router.put("/feature-flags/{key}/users/{email}", response_model=FeatureFlagsResponse)
async def grant_to_user(key: str, email: str, current: CurrentUser = Depends(require_admin)) -> FeatureFlagsResponse:
    await feature_flags.set_user_grant(current.user_id, key, email, True)
    return FeatureFlagsResponse(flags=await feature_flags.admin_overview())


@router.delete("/feature-flags/{key}/users/{email}", response_model=FeatureFlagsResponse)
async def revoke_from_user(key: str, email: str, current: CurrentUser = Depends(require_admin)) -> FeatureFlagsResponse:
    await feature_flags.set_user_grant(current.user_id, key, email, False)
    return FeatureFlagsResponse(flags=await feature_flags.admin_overview())


class SignupSourcesResponse(BaseModel):
    """Accounts opened in the window, by the link that brought them (``services/signup_source``)."""

    days: int
    rows: list[signup_source.SourceRow]


@router.get("/reports/signup-sources", response_model=SignupSourcesResponse)
async def signup_sources(days: int = Query(30, ge=1, le=365)) -> SignupSourcesResponse:
    return SignupSourcesResponse(days=days, rows=await signup_source.report(days))
