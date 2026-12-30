"""API configuration via pydantic-settings (US-8.1).

Distinct from the CLI's :mod:`acemusic.config` (which serves the ACE-Step client).
All API settings are namespaced under the ``ACEMUSIC_API_`` env prefix so they do
not collide with CLI or ACE-Step server variables.
"""

import ipaddress
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

from acemusic.constants import VALID_MODELS

DEFAULT_CORS_ORIGINS = ["http://localhost:3000", "http://localhost:8000"]

# HMAC only: the auth layer signs with a single shared secret. Allowing an
# asymmetric alg (e.g. RS256) without a key would fail at token-mint time rather
# than startup, so the allowed set is restricted to the HS family.
ALLOWED_JWT_ALGORITHMS = ("HS256", "HS384", "HS512")

# SameSite policies for the OAuth state cookie. "lax" suits a same-origin
# deployment (frontend and API behind one origin); "none" is required for a
# split-origin SPA so the cookie is sent on the cross-site callback (browsers
# also require Secure in that case).
ALLOWED_COOKIE_SAMESITE = ("lax", "strict", "none")


class ApiSettings(BaseSettings):
    """Runtime configuration for the FastAPI service.

    ``cors_allow_origins`` is annotated with :class:`~pydantic_settings.NoDecode`
    to disable pydantic-settings' default JSON decoding, so its env value can be a
    friendly comma-separated string (e.g. ``https://a.com,https://b.com``) rather
    than a JSON array. :meth:`_split_origins` performs the splitting.
    """

    model_config = SettingsConfigDict(
        env_prefix="ACEMUSIC_API_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    cors_allow_origins: Annotated[list[str], NoDecode] = DEFAULT_CORS_ORIGINS

    # MongoDB (US-8.2). Defaults target a local server; production/staging set
    # mongodb_url to an Atlas mongodb+srv:// string via the environment.
    mongodb_url: str = "mongodb://localhost:27017"
    mongodb_db_name: str = "acemusic"
    mongodb_min_pool_size: int = Field(default=10, ge=0)
    mongodb_max_pool_size: int = Field(default=100, ge=1)
    mongodb_server_selection_timeout_ms: int = Field(default=5000, ge=1)

    # OAuth2 providers (US-8.3). Credentials are issued per-provider in their
    # developer consoles; left unset until configured via the environment. A
    # provider is only usable once its three vars (id/secret/redirect_uri) are set.
    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_redirect_uri: str | None = None
    discord_client_id: str | None = None
    discord_client_secret: str | None = None
    discord_redirect_uri: str | None = None

    # Email sign-in by one-time code. Hidden, and inert, until both the Resend key and the
    # From address are set: until then /auth/email/* answer 503 without storing or sending
    # anything, and /auth/providers does not list "email". The From address must be on the
    # root domain (e.g. "Auto Music Studio <no-reply@automusicstudio.com>") for strict DMARC
    # alignment; Reply-To sends any reply to a real inbox.
    resend_api_key: str | None = None
    resend_api_url: str = "https://api.resend.com"
    email_from: str | None = None
    email_reply_to: str | None = None
    # Free-credit rules, off until the owner turns them on. When on: email sign-in refuses
    # throwaway domains, and a new account starts without the free monthly credits (and
    # doesn't get them monthly) when its address, read canonically, already has an account,
    # or when its network has already opened 3 new accounts that day. See services/free_credits.py.
    free_credit_rules_enabled: bool = False
    # While the rules are on: at most this many new accounts a UTC day, site-wide, get their free credits; later ones get
    # them with the first thing they create the next day. 0 turns the ceiling off.
    free_credit_daily_cap: int = 200

    # SoundCloud OAuth 2.1 + PKCE for distribution account-linking (US-13.2).
    # Separate from the login providers above: these link an *already
    # authenticated* user's SoundCloud account so the platform can upload tracks
    # on their behalf. Unusable until all three are set via the environment.
    soundcloud_client_id: str | None = None
    soundcloud_client_secret: str | None = None
    soundcloud_redirect_uri: str | None = None

    # JWT signing (US-8.3). ``jwt_secret_key`` has no default on purpose: the auth
    # layer raises a clear error if a token is minted while it is unset, rather
    # than silently signing with a guessable key. Lifetimes follow the common
    # short-access / longer-refresh pattern.
    jwt_secret_key: str | None = None
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = Field(default=15, ge=1)
    refresh_token_expire_days: int = Field(default=7, ge=1)

    # Async job processor (US-9.2). The processor runs as a background task inside
    # the API process, polling MongoDB for queued jobs. ``job_concurrency`` bounds
    # how many run at once; ``job_poll_interval`` is the idle sleep between polls
    # when the queue is empty; ``job_poll_timeout`` caps how long a single job
    # waits for ACE-Step before it is failed. ``job_processor_enabled`` lets a
    # deployment (or a test) run the API without the background worker.
    job_concurrency: int = Field(default=2, ge=1)
    job_poll_interval: float = Field(default=1.0, gt=0)
    job_poll_timeout: float = Field(default=600.0, gt=0)
    job_processor_enabled: bool = Field(default=True)

    # SoundCloud distribution-status poller (US-13.6). A background task that keeps
    # the SoundCloud channel's status in sync with the real track state.
    # ``soundcloud_poll_interval`` is the gap between cycles; ``soundcloud_poll_batch_size``
    # caps how many pending releases each cycle checks. Disable it (or run a
    # poller-less API) via ACEMUSIC_API_SOUNDCLOUD_POLLER_ENABLED=false.
    soundcloud_poller_enabled: bool = Field(default=True)
    # Floor at 5s so a misconfiguration can't hammer the SoundCloud API.
    soundcloud_poll_interval: float = Field(default=60.0, ge=5)
    soundcloud_poll_batch_size: int = Field(default=20, ge=1)

    # #581: where a banned user contests the ban (an address or URL), named in every suspended response.
    suspension_contact: str | None = None

    # Compute routing (US-11.1). ``compute_preference`` selects where a generation
    # runs when the request does not pin a ``compute_target``: ``*_first`` tries
    # the named target then falls back to the other; ``*_only`` never falls back
    # (a 503 surfaces when that target is down). ``local_url`` is the local
    # ACE-Step base URL whose ``/v1/stats`` endpoint is the availability probe;
    # it defaults to the conventional local port and is independent of the CLI's
    # ACE-Step config (which drives actual job execution).
    compute_preference: Literal["local_first", "remote_first", "local_only", "remote_only"] = "local_first"
    local_url: str = "http://localhost:8001"

    # US-25.1: where voice-training artefacts are written. ACE-Step's training
    # endpoints take *paths, not uploads*, and its path-safety check rejects
    # anything outside its own working directory -- so this must be the same
    # directory ACE-Step sees as ``./acemusic-voice-training``. Co-located by
    # default; a split deployment needs a shared volume here.
    voice_training_root: str = "./acemusic-voice-training"

    #: The editing tools (extend, cover, remix, repaint, sample, add vocal, full song, mashup) and custom voices hand
    #: the engine a file on the worker's own disk (``tasks/iterative.py``, ``voice_adapter.py``), so they only work
    #: where the engine runs on the same host as the API. Off by default: they're "coming soon" in the app and the API
    #: refuses them before charging. A deployment with a co-located engine turns them on with
    #: ACEMUSIC_API_EDITING_TOOLS_ENABLED=true.
    editing_tools_enabled: bool = False
    #: The editing tools switched on one by one, comma-separated (``extend,cover``): see ``services/editing_modes.py``.
    #: Unset or empty, every mode is off (unless ``editing_tools_enabled`` turns them all on for a co-located engine).
    editing_modes: str = ""
    #: Stems and MIDI switched on one by one on the RunPod worker, comma-separated (``stems,midi``): see
    #: ``services/extraction_modes.py``. Unset or empty, both stay off unless their libraries are on this host.
    extraction_modes: str = ""

    # RunPod serverless remote routing (US-11.2). The credentials are optional: a
    # deployment without them runs local-only — ``runpod_enabled`` is False, so the
    # routing engine reports remote unavailable (``*_first`` falls back, ``remote_only``
    # 503s) rather than crashing. ``runpod_timeout`` caps how long a remote job may run
    # before it is failed; ``runpod_poll_interval`` is the gap between status polls,
    # defaulted high to tolerate serverless cold starts without hammering the API.
    # ``runpod_timeout`` counts from submission, so it covers RunPod's queue (waiting for a free GPU)
    # and loading the image onto the machine (3-5 minutes cold), then the worker's own limits: up to
    # 480 s loading the models (``ACESTEP_STARTUP_TIMEOUT``) plus the song, within the endpoint's
    # execution limit (900 s). When it runs out, the processor cancels the RunPod job, so a job still
    # queued there never starts later for a job already failed and refunded.
    # ACE Music v1.1 Preview, ACE's hosted song model, as a paid model (``services/ace_music.py``). Off unless
    # ``ace_enabled`` is true and the key is set. The key is read from ``ACE_API_KEY`` (the production name) or
    # ``ACEMUSIC_API_ACE_API_KEY``, and is never logged.
    ace_enabled: bool = False
    ace_api_key: SecretStr | None = Field(
        default=None, validation_alias=AliasChoices("ACE_API_KEY", "ACEMUSIC_API_ACE_API_KEY", "ace_api_key")
    )
    ace_base_url: str = "https://api.acemusic.ai/v1"
    #: Songs per ACE request, each one ACE task (owner, 29 Dec 2026: one). Each song is charged (``credits.ace_request_cost``).
    #: Held at 1: when some of several songs fail, the made ones are kept and charged, but the job still reads as
    #: failed and refunded, and the Create page doesn't show them. More than one needs that partial result first.
    ace_versions: int = Field(default=1, ge=1, le=1)
    #: ACE tasks at once: what the account's top-up allows (1 at 10 USD). ACE jobs run on their own worker lane,
    #: with this many slots, so they never hold the shared ones.
    ace_concurrency: int = Field(default=1, ge=1, le=50)
    #: How many ACE requests may wait before new ones are refused before the charge.
    ace_queue_cap: int = Field(default=3, ge=1)
    #: How long one ACE request may take, from its first submit. ACE has no cancel, so this is generous.
    ace_timeout: float = Field(default=1800.0, gt=0)
    ace_poll_interval: float = Field(default=5.0, gt=0)

    # Modal, the backup song engine (``modal_client``, ``deploy/modal/ams_songs.py``). Built with the token from these
    # settings only, never from the environment; the token is never logged. Songs go to Modal only for the users in
    # ``modal_force_user_ids`` (QA's check) until the failover is built and switched on.
    #: The automatic failover (tasks/processor.py): a song RunPod can't take goes to Modal instead of failing. Off
    #: until QA's go-live checks pass; ignored without Modal's token.
    modal_failover_enabled: bool = False
    #: How long RunPod's queue may show no live worker (only throttled or unhealthy ones, or none) before a song moves
    #: to Modal, or fails with the failover off. Workers pulling the image (initializing) or booting (running) are
    #: live, so a cold start never counts. One number for both, the processor's ``runpod_queue_grace``.
    modal_failover_after_seconds: float = Field(default=180.0, gt=0)
    #: The models Modal's worker has loaded (deploy/modal/ams_songs.py: turbo). A forced song naming another model is
    #: refused before the charge, and the failover never moves one, so it is never quietly made with a different model.
    #: A song naming none runs on RunPod's primary model, and moves only if that one is here too. Comma-separated app
    #: names.
    modal_models: str = "turbo"
    modal_token_id: SecretStr | None = None
    modal_token_secret: SecretStr | None = None
    modal_app: str = "ams-songs-backup"
    modal_function: str = "generate"
    #: How long one song may take on Modal, from the spawn; the call is cancelled after it. The function's own limit
    #: is 900 s (``deploy/modal/ams_songs.py``), so this matches it.
    modal_timeout: float = Field(default=900.0, gt=0)
    modal_poll_interval: float = Field(default=5.0, gt=0)
    #: The most songs a UTC day that go to Modal (the owner's budget is the backstop). Over it, a song isn't sent.
    modal_daily_job_cap: int = Field(default=40, ge=0)
    #: User ids whose songs go straight to Modal, skipping RunPod: QA's account for the go-live checks. Comma-separated.
    modal_force_user_ids: str = ""

    runpod_api_key: str | None = None
    runpod_endpoint_id: str | None = None
    runpod_base_url: str = "https://api.runpod.ai/v2"
    runpod_timeout: float = Field(default=1200.0, gt=0)
    runpod_poll_interval: float = Field(default=5.0, gt=0)
    #: The most a remote job may wait in RunPod's queue before it is failed as "temporarily unavailable" (refunded),
    #: whatever ``/health`` says. Above a cold start's longest wait (the image, 3-5 minutes, then up to 480 s loading
    #: the models), below ``runpod_timeout``. A queue with no live worker at all fails sooner (the processor's
    #: health check, about 3-4 minutes).
    runpod_queue_timeout: float = Field(default=900.0, gt=0)
    #: The models the RunPod endpoint has loaded, comma-separated app names (``turbo,xl-turbo``): its
    #: ACESTEP_CONFIG_PATH, ACESTEP_CONFIG_PATH2 and ACESTEP_CONFIG_PATH3, at most three. ACE-Step quietly runs its
    #: primary model for any other name, so a remote request for one is refused before charging instead.
    runpod_models: str = "turbo"

    #: Where an editing job routed to RunPod stages its source song for the worker: the private R2 bucket the worker
    #: already delivers finished songs to (``ams-runpod-audio``), with a token limited to that bucket. The source goes
    #: under ``runpod/sources/<job id>/``, so the bucket's 1-day ``runpod/`` expiry backs up the processor's own
    #: clean-up, and reaches the worker as a presigned link that lasts an hour. Unset, editing jobs stay local-only.
    staging_bucket: str | None = None
    staging_endpoint_url: str | None = None
    staging_access_key_id: str | None = None
    staging_secret_access_key: str | None = None

    # RunPod Network Volume (US-11.5). ``runpod_network_volume_id`` names the
    # persisted weights volume that ``scripts/runpod-setup.py`` provisions once and
    # every serverless worker mounts; it is what ``GET /compute/remote/volume`` looks
    # up. It stays None on deployments that have not run the setup script (the
    # endpoint then 503s rather than crashing). ``runpod_rest_base_url`` is RunPod's
    # *management* REST API (volumes/pods) — a different host from the serverless
    # ``runpod_base_url`` above — overridable only to point at a staging proxy.
    runpod_network_volume_id: str | None = None
    # Mind the TLDs: management is api.runpod.IO/v2, serverless jobs are api.runpod.AI/v2.
    # REST v1 (rest.runpod.io/v1) was retired 2026-11-15 and no longer answers.
    runpod_rest_base_url: str = "https://api.runpod.io/v2"

    # Dolby.io Music Mastering (US-12.2). The credentials are optional: a
    # deployment without them runs with mastering disabled — ``dolby_enabled`` is
    # False, so the mastering worker fails a claimed job with a clear "not
    # configured" error rather than crashing the app. Both an app key and secret
    # are required (Dolby.io exchanges them for a short-lived bearer token).
    dolby_api_key: str | None = None
    dolby_api_secret: str | None = None

    # LANDR B2B Music Mastering (US-12.3). Optional fallback alongside Dolby.io;
    # the B2B API exchanges an app key/secret for a session token, mirroring
    # Dolby.io. ``landr_enabled`` is False unless both are set, so the
    # orchestrator skips LANDR in the fallback chain on a LANDR-less deployment.
    landr_api_key: str | None = None
    landr_api_secret: str | None = None

    # Bakuage AI Mastering (US-12.3). Optional cost-effective fallback (the end of
    # the Dolby -> LANDR -> Bakuage chain). Bakuage uses a single API-key bearer
    # token (no OAuth), so only one credential is required; ``bakuage_enabled`` is
    # False until it is set.
    bakuage_api_key: str | None = None

    # Cover art generation (US-13.1). Optional: a deployment without an OpenAI key
    # runs with artwork generation disabled — ``artwork_enabled`` is False, so the
    # artwork worker fails a claimed job with a clear "not configured" error rather
    # than crashing. ``artwork_generation_enabled`` is a manual kill-switch
    # independent of the key (e.g. to pause a working integration).
    openai_api_key: str | None = None
    artwork_generation_enabled: bool = True

    # AI video generation (US-22.1). Optional credentials for the hosted video
    # rendering provider; a deployment without them runs with video generation
    # disabled — ``video_enabled`` is False, so the video worker fails a claimed
    # job with a clear "not configured" error rather than crashing. The provider
    # is configured by base URL + bearer key (provider-generic, Runway/Pika-class).
    video_api_url: str | None = None
    video_api_key: str | None = None

    # Release identifiers (US-13.4). ISRC = country code + registrant code issued
    # by the platform operator's national agency; UPC = the operator's 7-digit GS1
    # company prefix. The defaults are demo placeholders ("US"/"A1B"/"0000000") so
    # codes are well-formed out of the box; a production deployment overrides them
    # with its own registered allocations via the environment.
    isrc_country_code: str = "US"
    isrc_registrant_code: str = "A1B"
    upc_prefix: str = "0000000"

    # Audio streaming rate limit (US-14.2). The /clips/{id}/stream endpoint is
    # public for public clips, so it is rate-limited per client IP to curb abuse.
    # In-memory fixed window; raise via the environment for higher-traffic
    # deployments (swap for a shared store if the API runs multiple workers).
    stream_rate_limit_per_minute: int = Field(default=100, ge=1)

    # Public discovery listings per client IP (#651). A bucket of their own, so browsing
    # Feed or Search can't spend the playback budget above.
    discover_rate_limit_per_minute: int = Field(default=120, ge=1)

    # Clip reports per user per hour (#534). The unique (clip, reporter) index
    # stops a repeat report, not one account reporting every public clip.
    report_rate_limit_per_hour: int = Field(default=20, ge=1)

    # US-28.5 (#342): one JSON object per log line (``text`` for plain lines in local development), and Sentry
    # error tracking when a DSN is set.
    log_format: Literal["json", "text"] = "json"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    sentry_dsn: str | None = None
    sentry_environment: str = "production"

    # US-28.4 (#341): per-user limits per minute, for the Free plan; Pro gets 3x, Enterprise 10x
    # (``utils.user_rate_limit.TIER_FACTORS``). Reads are GET/HEAD, writes everything else, generations billed jobs.
    # Reads leave room for the web app's own polling (job status every 2-2.5 s, several at once) plus browsing.
    rate_limit_reads_per_minute: int = Field(default=300, ge=1)
    rate_limit_writes_per_minute: int = Field(default=60, ge=1)
    rate_limit_generations_per_minute: int = Field(default=10, ge=1)

    # Reverse proxies whose forwarded client-IP header the limiter trusts (#283).
    # A same-origin BFF proxy calls the backend server-side, so every visitor
    # arrives as the proxy's egress IP and the per-IP limiter collapses to one
    # shared bucket. Listing the proxy's IP here lets the limiter key on the
    # real client from its X-Forwarded-For instead. Empty by default: trust
    # nobody, so a directly-reachable backend can't be evaded with a spoofed
    # header (the header is only honored when the peer is a listed proxy).
    trusted_proxies: Annotated[list[str], NoDecode] = []

    # Compute status endpoint (US-11.4). Per-target health-probe budget for
    # ``GET /api/v1/compute/status``; the local and remote checks run in parallel,
    # each bounded by this timeout, so the aggregate response stays well under the
    # issue's 5-second ceiling even when one target hangs. Bounded ``< 5`` so a
    # misconfiguration fails at startup rather than silently breaking that ceiling.
    compute_status_timeout: float = Field(default=3.0, gt=0, lt=5.0)

    # Stripe subscription billing (US-26.3). Optional, like every other provider
    # here: a deployment without them runs with billing disabled — ``stripe_enabled``
    # is False, so the billing endpoints 503 with "not configured" rather than the app
    # failing to boot. Everything *else* keeps working, which matters because the tier
    # a user already has is read from their own document, not from Stripe.
    #
    # ``stripe_webhook_secret`` is deliberately part of the enabled check: without it
    # the webhook cannot verify signatures, and an endpoint that mutates subscription
    # tiers must never accept an unverified caller. Better refused than open.
    stripe_secret_key: str | None = None
    stripe_webhook_secret: str | None = None
    #: The Stripe Price the Pro subscription checks out against (``price_...``). Kept as the Pro monthly price
    #: for deployments configured before #695; ``stripe_price_id_pro_monthly`` wins when both are set.
    stripe_price_id_pro: str | None = None
    #: #695: one recurring Price per plan and billing interval.
    stripe_price_id_pro_monthly: str | None = None
    stripe_price_id_pro_annual: str | None = None
    stripe_price_id_enterprise_monthly: str | None = None
    stripe_price_id_enterprise_annual: str | None = None
    #: Stripe Managed Payments (Stripe as merchant of record): checkout sessions set ``managed_payments[enabled]``.
    stripe_managed_payments: bool = False
    #: Where Stripe returns the musician after checkout. Frontend routes, not API ones.
    stripe_success_url: str = "http://localhost:3000/settings/billing?checkout=success"
    stripe_cancel_url: str = "http://localhost:3000/settings/billing?checkout=cancelled"
    #: While no song engine is live, refuse upgrades and top-ups and tell visitors that song making is coming soon, so
    #: nobody pays for credits they can't spend. Off by default; a deployment turns it on with
    #: ACEMUSIC_API_SALES_PAUSED=true in its env file and off again by removing the line. Webhooks and the billing
    #: portal keep working either way, so an existing subscriber is never stranded.
    sales_paused: bool = False

    @property
    def stripe_enabled(self) -> bool:
        """True only when Stripe is configured well enough to be used *safely*.

        Requires the price id as well as the credentials: a checkout session with no
        price is a 400 from Stripe at click time, which is a worse failure than an
        honest "billing is not configured" at the door.
        """
        return bool(self.stripe_secret_key and self.stripe_webhook_secret and self.stripe_price_tiers)

    def stripe_price_id(self, plan: str, interval: str) -> str | None:
        """The configured Price for ``plan`` billed every ``interval`` (``month`` or ``year``), if any."""
        return {
            ("pro", "month"): self.stripe_price_id_pro_monthly or self.stripe_price_id_pro,
            ("pro", "year"): self.stripe_price_id_pro_annual,
            ("enterprise", "month"): self.stripe_price_id_enterprise_monthly,
            ("enterprise", "year"): self.stripe_price_id_enterprise_annual,
        }.get((plan, interval))

    @property
    def stripe_price_tiers(self) -> dict[str, str]:
        """Each configured Price id and the tier a paid subscription on it grants."""
        pairs = [(plan, interval) for plan in ("pro", "enterprise") for interval in ("month", "year")]
        configured = {price: plan for plan, interval in pairs if (price := self.stripe_price_id(plan, interval))}
        # Subscribers who checked out on the pre-#695 Price stay Pro after PRICE_ID_PRO_MONTHLY replaces it.
        return ({self.stripe_price_id_pro: "pro"} if self.stripe_price_id_pro else {}) | configured

    @property
    def staging_enabled(self) -> bool:
        """True only when all four source-staging settings are set (editing jobs can run on RunPod)."""
        return bool(
            self.staging_bucket
            and self.staging_endpoint_url
            and self.staging_access_key_id
            and self.staging_secret_access_key
        )

    @property
    def ace_ready(self) -> bool:
        """True only when ACE Music is switched on and has its key."""
        return bool(self.ace_enabled and self.ace_api_key and self.ace_api_key.get_secret_value())

    @property
    def modal_ready(self) -> bool:
        """True only when Modal's token id and secret are both set."""
        return bool(
            self.modal_token_id
            and self.modal_token_id.get_secret_value()
            and self.modal_token_secret
            and self.modal_token_secret.get_secret_value()
        )

    @property
    def modal_failover_on(self) -> bool:
        """True only when the failover is switched on and Modal has its token."""
        return bool(self.modal_failover_enabled and self.modal_ready)

    @property
    def modal_model_set(self) -> frozenset[str]:
        """``modal_models`` as a set of app model names."""
        return frozenset(name.strip() for name in self.modal_models.split(",") if name.strip())

    @property
    def modal_force_user_set(self) -> frozenset[str]:
        """``modal_force_user_ids`` as a set."""
        return frozenset(user.strip() for user in self.modal_force_user_ids.split(",") if user.strip())

    @property
    def runpod_enabled(self) -> bool:
        """True only when both RunPod credentials are configured (remote routing is usable)."""
        return bool(self.runpod_api_key and self.runpod_endpoint_id)

    @property
    def runpod_model_set(self) -> frozenset[str]:
        """``runpod_models`` as a set of app model names."""
        return frozenset(name.strip() for name in self.runpod_models.split(",") if name.strip())

    @property
    def runpod_primary_model(self) -> str:
        """The first of ``runpod_models``: ACE-Step's primary, which runs any request that names no model."""
        return next(name.strip() for name in self.runpod_models.split(",") if name.strip())

    @field_validator("runpod_models")
    @classmethod
    def _check_runpod_models(cls, value: str) -> str:
        names = [name.strip() for name in value.split(",") if name.strip()]
        unknown = sorted(set(names) - VALID_MODELS)
        if len(set(names)) != len(names):
            raise ValueError(f"runpod_models names a model twice: {value!r}")
        if not names or unknown:
            raise ValueError(f"runpod_models must name one to three of {sorted(VALID_MODELS)}; got {value!r}")
        if len(names) > 3:
            raise ValueError("runpod_models: an ACE-Step server loads at most three models")
        return value

    @property
    def dolby_enabled(self) -> bool:
        """True only when both Dolby.io credentials are configured (mastering is usable)."""
        return bool(self.dolby_api_key and self.dolby_api_secret)

    @property
    def landr_enabled(self) -> bool:
        """True only when both LANDR B2B credentials are configured."""
        return bool(self.landr_api_key and self.landr_api_secret)

    @property
    def bakuage_enabled(self) -> bool:
        """True only when the Bakuage API key is configured."""
        return bool(self.bakuage_api_key)

    @property
    def artwork_enabled(self) -> bool:
        """True only when artwork generation is configured and not kill-switched."""
        return bool(self.openai_api_key and self.artwork_generation_enabled)

    @property
    def video_enabled(self) -> bool:
        """True only when the video-generation provider is fully configured."""
        return bool(self.video_api_url and self.video_api_key)

    # OAuth ``state`` cookie policy (issue #110, login-CSRF binding). The login
    # flow sets a per-client nonce cookie that the callback requires.
    # ``oauth_cookie_secure`` marks it Secure (HTTPS-only); keep True in
    # production, set False only for local/dev or tests over plain HTTP.
    # ``oauth_cookie_samesite`` is "lax" for a same-origin frontend/API; a
    # split-origin SPA must use "none" (which the browser only honours when the
    # cookie is also Secure, i.e. over HTTPS) so the cookie is sent on the
    # cross-site callback.
    oauth_cookie_secure: bool = True
    oauth_cookie_samesite: str = "lax"

    @field_validator("local_url")
    @classmethod
    def _check_local_url(cls, value: str) -> str:
        """Reject a malformed local_url at startup, not at probe time.

        Without a scheme/host the availability probe would raise an
        ``httpx.InvalidURL`` (not an ``httpx.HTTPError``, so it escapes the
        probe's catch) and surface as a 500. Validating here turns a
        misconfiguration into a clear startup error instead.
        """
        parsed = urlsplit(value.strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"local_url {value!r} must be an absolute http(s):// URL")
        return value.strip()

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("oauth_cookie_samesite")
    @classmethod
    def _check_cookie_samesite(cls, value: str) -> str:
        """Normalize and validate the SameSite policy at parse time."""
        normalized = value.strip().lower()
        if normalized not in ALLOWED_COOKIE_SAMESITE:
            raise ValueError(
                f"oauth_cookie_samesite {value!r} is not supported; "
                f"choose one of {', '.join(ALLOWED_COOKIE_SAMESITE)}"
            )
        return normalized

    @model_validator(mode="after")
    def _samesite_none_requires_secure(self) -> "ApiSettings":
        """SameSite=None cookies are ignored by browsers unless also Secure."""
        if self.oauth_cookie_samesite == "none" and not self.oauth_cookie_secure:
            raise ValueError(
                "oauth_cookie_samesite='none' requires oauth_cookie_secure=True (browsers ignore it otherwise)."
            )
        return self

    @field_validator("isrc_country_code")
    @classmethod
    def _check_isrc_country_code(cls, value: str) -> str:
        """ISRC country code is exactly two uppercase letters (US-13.4).

        Validated here so a misconfiguration fails at startup, not silently at
        mint time as a malformed ISRC the generator can't reject.
        """
        if not re.fullmatch(r"[A-Z]{2}", value):
            raise ValueError(f"isrc_country_code {value!r} must be exactly two uppercase letters")
        return value

    @field_validator("isrc_registrant_code")
    @classmethod
    def _check_isrc_registrant_code(cls, value: str) -> str:
        """ISRC registrant code is exactly three uppercase alphanumerics (US-13.4)."""
        if not re.fullmatch(r"[A-Z0-9]{3}", value):
            raise ValueError(f"isrc_registrant_code {value!r} must be exactly three uppercase alphanumerics")
        return value

    @field_validator("upc_prefix")
    @classmethod
    def _check_upc_prefix(cls, value: str) -> str:
        """GS1 company prefix is exactly seven digits, so prefix + 5-digit item +
        check digit form a valid 13-digit EAN-13 (US-13.4)."""
        if not re.fullmatch(r"\d{7}", value):
            raise ValueError(f"upc_prefix {value!r} must be exactly seven digits")
        return value

    @field_validator("jwt_algorithm")
    @classmethod
    def _check_jwt_algorithm(cls, value: str) -> str:
        """Reject non-HMAC algorithms at parse time, not at token-mint time."""
        if value not in ALLOWED_JWT_ALGORITHMS:
            raise ValueError(
                f"jwt_algorithm {value!r} is not supported; " f"choose one of {', '.join(ALLOWED_JWT_ALGORITHMS)}"
            )
        return value

    @model_validator(mode="after")
    def _check_pool_bounds(self) -> "ApiSettings":
        """Catch misconfigured pool sizes at parse time, not during DB init."""
        if self.mongodb_min_pool_size > self.mongodb_max_pool_size:
            raise ValueError(
                f"mongodb_min_pool_size ({self.mongodb_min_pool_size}) cannot exceed "
                f"mongodb_max_pool_size ({self.mongodb_max_pool_size})"
            )
        return self

    @property
    def email_signin_enabled(self) -> bool:
        """True once email code sign-in can work: a sender key, a From address, and a secret to key the codes with."""
        return bool(self.resend_api_key and self.email_from and self.jwt_secret_key)

    @property
    def trusted_proxy_set(self) -> frozenset[str]:
        """Trusted-proxy addresses and CIDRs, deduplicated for the limiter."""
        return frozenset(self.trusted_proxies)

    @field_validator("trusted_proxies", mode="before")
    @classmethod
    def _split_trusted_proxies(cls, value: object) -> object:
        """Accept a comma-separated string of addresses or CIDRs; blank/unset -> [] (trust nobody)."""
        if isinstance(value, str):
            return [ip.strip() for ip in value.split(",") if ip.strip()]
        return value

    @field_validator("trusted_proxies")
    @classmethod
    def _require_addresses(cls, entries: list[str]) -> list[str]:
        """Reject a typo at startup; otherwise it would raise on every rate-limited request."""
        for entry in entries:
            try:
                ipaddress.ip_network(entry, strict=False)
            except ValueError as error:
                raise ValueError(f"trusted proxy {entry!r} is not an IP address or CIDR") from error
        return entries

    @field_validator("cors_allow_origins", mode="before")
    @classmethod
    def _split_origins(cls, value: object) -> object:
        """Accept a comma-separated string or an already-parsed list.

        A blank string falls back to the defaults, matching the CLI's
        "empty env var == unset" convention (see acemusic.config) so the
        shipped `.env.example` (ACEMUSIC_API_CORS_ALLOW_ORIGINS=) does not
        silently disable local CORS.
        """
        if isinstance(value, str):
            origins = [origin.strip() for origin in value.split(",") if origin.strip()]
            return origins or DEFAULT_CORS_ORIGINS
        return value
