"""FastAPI application factory and ASGI entrypoint (US-8.1).

Run for development with::

    uv run uvicorn acemusic.api.main:app --reload

Routes are versioned under ``/api/v1``. OpenAPI docs are served at ``/docs``
(Swagger UI) and ``/redoc``.
"""

import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from acemusic import __version__
from acemusic.ace_music_client import AceMusicClient
from acemusic.modal_client import ModalClient
from acemusic.runpod_client import RunPodClient

from . import database, errors, observability
from .auth import email_code, oauth
from .errors import error_response
from .exceptions import AccountSuspendedError, DuplicateIdentifierError, HandleConflictError
from .routers import (
    admin,
    artwork,
    auth,
    batch,
    billing,
    clips,
    compute,
    credits,
    daw_export,
    discover,
    distribution,
    editing,
    editing_modes as editing_modes_router,
    extraction,
    generation,
    health,
    iterative,
    jobs,
    labs,
    mastering,
    models,
    presets,
    queue,
    releases,
    studio,
    users,
    videos,
    voice_models,
    workspaces,
)
from .services import (
    ace_music,
    editing_modes,
    extraction_modes,
    free_credits,
    modal_songs,
    moderation as moderation_service,
)
from .services.credits import UPGRADE_URL, FreeCreditsTomorrowError, InsufficientCreditsError
from .services.screening import ContentBlockedError
from .services.source_staging import SourceStager
from .settings import ApiSettings
from .tasks.artwork import get_image_client
from .tasks.mastering import get_mastering_orchestrator
from .tasks.processor import JobProcessor
from .tasks.soundcloud_poller import SoundCloudStatusPoller
from .tasks.video import get_video_client
from .utils.rate_limit import FixedWindowRateLimiter as RateLimiter
from .utils.user_rate_limit import UserRateLimitMiddleware, UserRateLimits

API_V1_PREFIX = "/api/v1"

logger = logging.getLogger(__name__)


def _ensure_app_logging() -> None:
    """Make ``acemusic`` INFO logs visible when served (e.g. via uvicorn).

    uvicorn configures only its own loggers, so application logs (the MongoDB
    connection success/failure) would otherwise be silent. Attach a stream
    handler to the ``acemusic`` logger once, without touching the root logger.
    """
    app_logger = logging.getLogger("acemusic")
    if not app_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s - %(message)s"))
        app_logger.addHandler(handler)
        app_logger.setLevel(logging.INFO)
        app_logger.propagate = False


def create_app(settings: ApiSettings | None = None) -> FastAPI:
    """Build and configure the FastAPI application.

    Accepts an optional ``settings`` instance for testing; defaults to
    environment-derived :class:`ApiSettings`.

    The app connects to MongoDB on startup (and closes on shutdown) via the
    lifespan handler. A failed connection aborts startup (fail-fast). Note that
    Starlette only runs the lifespan when the app is actually served (uvicorn) or
    when a test uses ``TestClient`` as a context manager — plain ``TestClient``
    instantiation does not, so HTTP-surface unit tests need no live database.
    """
    settings = settings or ApiSettings()
    free_credits.configure(settings)
    if settings.log_format == "text":
        _ensure_app_logging()

    @asynccontextmanager
    async def lifespan(app_: FastAPI):
        client = await database.init_db(settings)
        app_.state.mongo_client = client
        # Names only, so a provider that is missing its settings shows here rather than at someone's sign-in (#813).
        logger.info("OAuth sign-in providers configured: %s", ", ".join(oauth.configured_providers(settings)) or "none")
        editing_modes.log_at_startup(settings)
        extraction_modes.log_at_startup(settings)
        ace_music.log_at_startup(settings)
        modal_songs.log_at_startup(settings)
        await moderation_service.reconcile_owner_stamps()
        # Start the background job processor (US-9.2) once the DB is up. It polls
        # for queued jobs and runs them in-process; disable it (or run a
        # processor-less API) via ACEMUSIC_API_JOB_PROCESSOR_ENABLED=false. The
        # try/finally wraps processor start too, so a start() failure still closes
        # the DB client rather than leaking it.
        processor: JobProcessor | None = None
        poller: SoundCloudStatusPoller | None = None
        try:
            if settings.job_processor_enabled:
                # Wire the RunPod backend (US-11.2) only when configured, so a
                # local-only deployment runs unchanged; routing already reports
                # remote unavailable when runpod_enabled is False.
                runpod_factory = None
                if settings.runpod_enabled:
                    runpod_factory = lambda: RunPodClient(  # noqa: E731 - small closure over settings
                        endpoint_id=settings.runpod_endpoint_id,
                        api_key=settings.runpod_api_key,
                        base_url=settings.runpod_base_url,
                    )
                processor = JobProcessor(
                    concurrency=settings.job_concurrency,
                    poll_interval=settings.job_poll_interval,
                    poll_timeout=settings.job_poll_timeout,
                    # #429: the setting existed and nothing passed it on, so the worker kept
                    # writing to its own default relative to the process's working directory.
                    # In a container that means bypassing the mounted volume entirely — and
                    # a setting that is read but ignored is worse than a missing one,
                    # because it looks configured.
                    voice_training_root=settings.voice_training_root,
                    runpod_client_factory=runpod_factory,
                    # Editing jobs routed to RunPod stage their source song in the worker's bucket; without the
                    # staging settings they stay local-only (routing never sends them remote).
                    source_stager_factory=(
                        (lambda job_id: SourceStager.from_settings(settings, job_id))
                        if settings.staging_enabled
                        else None
                    ),
                    runpod_timeout=settings.runpod_timeout,
                    runpod_queue_timeout=settings.runpod_queue_timeout,
                    # How long RunPod may show no live worker before a song fails, or moves to Modal with the
                    # failover on: one number for both.
                    runpod_queue_grace=settings.modal_failover_after_seconds,
                    runpod_poll_interval=settings.runpod_poll_interval,
                    # Mastering (US-12.2 Dolby.io + US-12.3 LANDR/Bakuage
                    # fallback): the orchestrator selects the requested backend
                    # and falls back across the configured services on failure.
                    # It is always wired so the handler can produce a clear "not
                    # configured" error when no mastering credentials are set.
                    mastering_orchestrator_factory=lambda: get_mastering_orchestrator(settings),
                    # Cover art (US-13.1): the factory yields the image client when
                    # an OpenAI key is set, else None — the handler then fails a
                    # claimed job with a clear "not configured" error.
                    image_client_factory=lambda: get_image_client(settings),
                    # Video (US-22.1): the factory yields the video client when
                    # the provider URL/key are set, else None — the handler then
                    # fails a claimed job with a clear "not configured" error.
                    video_client_factory=lambda: get_video_client(settings),
                    # ACE Music (services/ace_music.py): its own worker lane, only while it is switched on.
                    ace_music_client_factory=(
                        (
                            lambda: AceMusicClient(
                                settings.ace_api_key.get_secret_value(), base_url=settings.ace_base_url
                            )
                        )
                        if settings.ace_ready
                        else None
                    ),
                    ace_music_concurrency=settings.ace_concurrency,
                    ace_music_timeout=settings.ace_timeout,
                    ace_music_poll_interval=settings.ace_poll_interval,
                    # Modal (services/modal_songs.py): only with its token, built from the settings, never the env.
                    modal_client_factory=(
                        (
                            lambda: ModalClient(
                                settings.modal_token_id.get_secret_value(),
                                settings.modal_token_secret.get_secret_value(),
                                app=settings.modal_app,
                                function=settings.modal_function,
                            )
                        )
                        if settings.modal_ready
                        else None
                    ),
                    modal_timeout=settings.modal_timeout,
                    modal_poll_interval=settings.modal_poll_interval,
                    modal_failover=settings.modal_failover_on,
                    modal_models=settings.modal_model_set,
                    modal_daily_job_cap=settings.modal_daily_job_cap,
                    runpod_primary_model=settings.runpod_primary_model,
                )
                await processor.start()
            app_.state.job_processor = processor

            # SoundCloud distribution-status poller (US-13.6): keeps the SoundCloud
            # channel status in sync with the real track state. Independent of the
            # job processor and gated by its own flag.
            if settings.soundcloud_poller_enabled:
                poller = SoundCloudStatusPoller(
                    settings,
                    poll_interval=settings.soundcloud_poll_interval,
                    batch_size=settings.soundcloud_poll_batch_size,
                )
                await poller.start()
            app_.state.soundcloud_poller = poller
            yield
        finally:
            if poller is not None:
                await poller.stop()
            if processor is not None:
                await processor.stop()
            await database.close_db(client)

    app = FastAPI(
        title="Auto Music Studio API",
        version=__version__,
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )
    app.state.settings = settings
    app.state.start_time = time.monotonic()
    # US-14.2: per-client in-memory limiter for the streaming endpoint. Set on
    # app.state (not module-global) so each app instance — and each test — gets
    # an isolated window.
    app.state.stream_limiter = RateLimiter(settings.stream_rate_limit_per_minute)
    app.state.discover_limiter = RateLimiter(
        settings.discover_rate_limit_per_minute, detail="Too many discovery requests; slow down."
    )
    app.state.report_limiter = RateLimiter(
        settings.report_rate_limit_per_hour, 3600, detail="You have sent too many reports. Please try again later."
    )
    # Email code sign-in, per client IP. In memory on purpose: IPs are never written to disk. The per-address
    # limits, and the wrong-guess count on each code, live in the database instead (auth/email_code.py).
    _code_wait = "Too many sign-in codes from this network. Please wait and try again."
    app.state.email_start_hour_limiter = RateLimiter(email_code.IP_SENDS_PER_HOUR, 3600, detail=_code_wait)
    app.state.email_start_day_limiter = RateLimiter(email_code.IP_SENDS_PER_DAY, 86400, detail=_code_wait)
    app.state.email_verify_limiter = RateLimiter(
        email_code.IP_VERIFIES_PER_HOUR, 3600, detail="Too many sign-in attempts. Please wait and try again."
    )
    # The free-credit rules' new-accounts-per-network count is stored instead (services/free_credits, #878).

    # #342: JSON logs, error tracking, and a request id outermost, so every response (a 429 or a CORS reply too)
    # carries one and every log line of the request can be found by it.
    observability.configure_logging(settings)
    observability.configure_error_tracking(settings)

    # #341: per-user, per-kind limits. Added before CORS so CORS wraps it, and a browser can read the 429.
    app.state.user_limits = UserRateLimits(settings)
    app.add_middleware(UserRateLimitMiddleware, limits=app.state.user_limits, settings=settings)

    # allow_credentials=True is incompatible with a wildcard allow_origins=["*"]
    # (browsers reject the combination). _split_origins in settings.py never
    # produces "*", so explicit origins are always used here.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allow_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(observability.RequestIdMiddleware)

    # Public routers: health is a liveness probe and auth is the login surface,
    # so neither is gated. Every FUTURE router that exposes user data (workspaces,
    # clips, jobs, …) MUST protect itself with
    # ``APIRouter(..., dependencies=[Depends(get_current_user)])`` (see
    # acemusic.api.auth.dependencies) so all /api/v1 routes except health and auth
    # require a valid Bearer access token.
    app.include_router(health.router, prefix=API_V1_PREFIX)
    app.include_router(auth.router, prefix=API_V1_PREFIX)
    app.include_router(users.router, prefix=API_V1_PREFIX)
    app.include_router(voice_models.router, prefix=API_V1_PREFIX)
    app.include_router(models.router, prefix=API_V1_PREFIX)
    app.include_router(editing_modes_router.router, prefix=API_V1_PREFIX)
    app.include_router(generation.router, prefix=API_V1_PREFIX)
    app.include_router(jobs.router, prefix=API_V1_PREFIX)
    app.include_router(clips.router, prefix=API_V1_PREFIX)
    # US-14.2: public streaming router (no blanket auth) shares the /clips prefix.
    app.include_router(clips.stream_router, prefix=API_V1_PREFIX)
    app.include_router(editing.router, prefix=API_V1_PREFIX)
    app.include_router(artwork.router, prefix=API_V1_PREFIX)
    app.include_router(artwork.public_router, prefix=API_V1_PREFIX)
    app.include_router(extraction.router, prefix=API_V1_PREFIX)
    app.include_router(credits.router, prefix=API_V1_PREFIX)
    app.include_router(billing.router, prefix=API_V1_PREFIX)
    app.include_router(daw_export.router, prefix=API_V1_PREFIX)
    app.include_router(studio.router, prefix=API_V1_PREFIX)
    app.include_router(iterative.router, prefix=API_V1_PREFIX)
    app.include_router(batch.router, prefix=API_V1_PREFIX)
    app.include_router(workspaces.router, prefix=API_V1_PREFIX)
    app.include_router(presets.router, prefix=API_V1_PREFIX)
    app.include_router(compute.router, prefix=API_V1_PREFIX)
    app.include_router(mastering.router, prefix=API_V1_PREFIX)
    app.include_router(distribution.router, prefix=API_V1_PREFIX)
    app.include_router(releases.router, prefix=API_V1_PREFIX)
    app.include_router(queue.router, prefix=API_V1_PREFIX)
    app.include_router(videos.router, prefix=API_V1_PREFIX)
    # US-22.3 delivery reads (metadata/playback/for-clip) open for the public song page.
    app.include_router(videos.public_router, prefix=API_V1_PREFIX)
    # #651: anonymous public discovery listings (Feed, Explore, Search).
    app.include_router(discover.router, prefix=API_V1_PREFIX)
    app.include_router(admin.router, prefix=API_V1_PREFIX)
    app.include_router(labs.router, prefix=API_V1_PREFIX)

    errors.install(app)

    # A handle collision surfaces from the service layer as a domain exception;
    # translate it to 409 Conflict here so the router stays free of HTTP plumbing.
    @app.exception_handler(HandleConflictError)
    async def _handle_conflict(_request: Request, _exc: HandleConflictError) -> JSONResponse:
        return error_response(409, "Handle already taken", "handle_taken")

    # US-27.3: every ban check (auth, tier reads, charge_and_create) answers the same way.
    @app.exception_handler(AccountSuspendedError)
    async def _account_suspended(_request: Request, _exc: AccountSuspendedError) -> JSONResponse:
        contact = settings.suspension_contact or "the platform's support team"
        detail = f"This account has been suspended. To contest it, contact {contact}."
        return error_response(403, detail, "account_suspended")

    # A release/clip identifier collision (US-13.4) surfaces from the service as a
    # domain exception; map it to 409 with the offending field named.
    @app.exception_handler(DuplicateIdentifierError)
    async def _duplicate_identifier(_request: Request, exc: DuplicateIdentifierError) -> JSONResponse:
        return error_response(409, f"{exc.field} already in use", "duplicate_identifier")

    # US-26.1: one 402 shape for every billed action, so a client can handle
    # "out of credits" once. Keys match what the routers already hand-rolled;
    # ``upgrade_url`` is what turns a dead end into something the musician can act on.
    @app.exception_handler(InsufficientCreditsError)
    async def _insufficient_credits(_request: Request, exc: InsufficientCreditsError) -> JSONResponse:
        return JSONResponse(
            status_code=402,
            content={
                "code": "insufficient_credits",
                "detail": {
                    "error": "insufficient_credits",
                    "balance": exc.balance,
                    "required": exc.required,
                    "message": (
                        free_credits.DEFERRED_NOTICE
                        if isinstance(exc, FreeCreditsTomorrowError)
                        else (
                            f"This action needs {exc.required:g} credits and you have {exc.balance:g}. "
                            "Top up or upgrade your plan to continue."
                        )
                    ),
                    "upgrade_url": UPGRADE_URL,
                },
            },
        )

    # US-27.1: 422 with a plain-string detail, which the web create flow already shows
    # inline next to the form, so the musician sees why and can rephrase.
    @app.exception_handler(ContentBlockedError)
    async def _content_blocked(_request: Request, exc: ContentBlockedError) -> JSONResponse:
        return error_response(422, str(exc), "content_blocked")

    return app


app = create_app()
