"""Async job processor (US-9.2, generalised for multiple job types in US-10.1).

A background worker that drives queued jobs to completion inside the FastAPI
process. It polls MongoDB for ``status=queued`` jobs — a stateless,
restart-safe design that mirrors how a future Celery/Redis swap would behave —
atomically claims each, dispatches it to the handler registered for its
``job_type`` (generation runs ACE-Step and stores the audio; editing handlers
live in :mod:`acemusic.api.tasks.editing`), and transitions the job
``queued -> processing -> completed | failed``.

The ACE-Step client and storage backend are synchronous, so their blocking calls
run in a worker thread (:func:`asyncio.to_thread`) to keep the event loop
responsive. Concurrency is bounded by an :class:`asyncio.Semaphore`; :meth:`stop`
cancels in-flight work for a graceful shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import re
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from datetime import timedelta
from functools import partial
from typing import Any

from beanie import PydanticObjectId
from beanie.operators import In
from pymongo import ASCENDING, DESCENDING, ReturnDocument

from acemusic.ace_music_client import AceMusicClient
from acemusic.client import AceStepClient
from acemusic.config import load_config
from acemusic.image_client import ImageGenerationClient
from acemusic.mastering_orchestrator import MasteringOrchestrator
from acemusic.modal_client import ModalClient
from acemusic.runpod_client import RunPodClient, RunPodError
from acemusic.storage import StorageBackend, get_storage_backend
from acemusic.utils import get_duration
from acemusic.video_client import VideoGenerationService

from .. import database
from ..models import Clip, Job, JobStatus
from ..models.common import utcnow
from ..services import ace_music, credits as credits_service, modal_songs
from ..services.source_staging import SourceStager
from .ace_music import run_ace_job
from .artwork import ARTWORK_JOB_HANDLERS
from .common import ComputeRefusedError, JobProcessingError, failure_message, store_clip as store_uploaded_clip
from .daw_export import DAW_EXPORT_JOB_HANDLERS
from .editing import EDIT_JOB_HANDLERS
from .export import EXPORT_JOB_HANDLERS
from .extraction import EXTRACTION_JOB_HANDLERS, RemoteExtraction
from .iterative import ITERATIVE_JOB_HANDLERS
from .mastering import MASTERING_JOB_HANDLERS
from .modal_songs import run_modal_job
from .studio import STUDIO_JOB_HANDLERS
from .video import VIDEO_JOB_HANDLERS
from .voice_adapter import active_voice, resolve_weights
from .voice_training import TRAINING_ROOT as VOICE_TRAINING_ROOT, VOICE_TRAINING_JOB_HANDLERS

logger = logging.getLogger(__name__)

# How long a shutdown waits for a RunPod submit already in flight, so a job it accepts can be cancelled.
_SUBMIT_GRACE_SECONDS = 15.0

# query_result already normalises ACE-Step's integer status codes to these.
_TERMINAL_STATES = {"completed", "failed"}


def _runpod_timing(job: Job, task_id: str, result: dict[str, Any]) -> dict[str, int] | None:
    """Log RunPod's timings for a finished job, failed ones included (they use GPU time too), and return them for
    the job's stored result. GPU cost per song is measured from these; users never see them."""
    timing = {key: result[key] for key in ("delay_ms", "execution_ms") if key in result}
    if not timing:
        return None
    logger.info(
        "RunPod job %s (job %s) %s: delay %s ms, execution %s ms",
        task_id,
        job.id,
        result.get("status"),
        timing.get("delay_ms"),
        timing.get("execution_ms"),
        extra={"fields": {"runpod_job": task_id, "job_id": str(job.id), **timing}},
    )
    return timing


# input_params is the verbatim GenerationRequest snapshot. submit_task accepts a
# focused subset; anything else (API-only fields) is ignored. prompt/duration/
# format are mapped explicitly below.
_SUBMIT_FIELDS = (
    "style",
    "lyrics",
    "vocal_language",
    "instrumental",
    "bpm",
    "key",
    "time_signature",
    "seed",
    "inference_steps",
    "weirdness",
    "style_influence",
    "thinking",
    "model",
    "mode",
    "sound_type",
)

# #734: an untitled generation is named after the start of its prompt.
_DERIVED_TITLE_MAX = 60
_SECTION_TAG = re.compile(r"\[[^\]]*\]")


JobHandler = Callable[[Job], Awaitable[dict[str, Any]]]


def _default_client_factory() -> AceStepClient:
    """Build an ACE-Step client from the CLI config (env > .env > config.yaml)."""
    config = load_config()
    if not config.api_url:
        raise JobProcessingError("ACE-Step base URL is not configured (set ACEMUSIC_BASE_URL).")
    return AceStepClient(base_url=config.api_url, api_key=config.api_key)


def _first_worded_line(texts: Iterable[str]) -> str | None:
    """The first line, across ``texts`` in order, that still has words once section tags are dropped."""
    lines = (" ".join(_SECTION_TAG.sub(" ", line).split()) for text in texts for line in text.splitlines())
    return next((line for line in lines if line), None)


def _shorten_title(text: str) -> str:
    """``text`` cut at a word boundary with an ellipsis once it is over the derived-title length."""
    if len(text) <= _DERIVED_TITLE_MAX:
        return text
    return text[:_DERIVED_TITLE_MAX].rsplit(" ", 1)[0] + "…"


#: RunPod answers that turn the work away rather than reject our request: authentication or billing (an empty balance
#: can answer any of 401, 402 or 403), rate limits, and server errors that outlived the client's retries.
_REFUSAL_STATUSES = frozenset({401, 402, 403, 429})


class _MoveToModal(Exception):
    """RunPod couldn't take a song (it refused it, or no worker could start) and the failover may move it.

    ``failure`` is what the job fails with if Modal's daily cap turns out to be reached when it moves."""

    def __init__(self, failure: Exception) -> None:
        super().__init__(str(failure))
        self.failure = failure


def _submit_failure(job_id: object, exc: RunPodError) -> Exception:
    """What a failed RunPod submit fails the job with. A refusal says song making is temporarily unavailable; a 400
    or 422 is a request this app built wrongly, so it keeps the generic message and is logged loudly; a transport
    failure keeps its own (busy) message."""
    status = exc.status_code
    if status is not None and (status in _REFUSAL_STATUSES or status >= 500):
        logger.warning("RunPod refused job %s (HTTP %s): failing it as unavailable", job_id, status)
        return ComputeRefusedError()
    if status in (400, 422):
        logger.error("RunPod rejected job %s as a bad request (HTTP %s): a bug in what this app sends", job_id, status)
    return exc


class RemoteEditClient:
    """A RunPod client for editing jobs: source paths on this host become links the worker downloads.

    The iterative handlers pass ``src_audio_path`` (and a mashup's ``ref_audio_path``) as they do for the local
    engine; here each file is staged in the bucket and sent as ``src_audio_url`` / ``reference_audio_url``. It has no
    ``base_url``, so ``active_voice`` sets no LoRA (RunPod has no voice endpoints; the router refuses a voice there).
    """

    base_url = None
    _LINKS = {
        "src_audio_path": "src_audio_url",
        "ref_audio_path": "reference_audio_url",
        "reference_audio_path": "reference_audio_url",
    }

    def __init__(self, runpod: RunPodClient, stager: SourceStager, job_id: object = None) -> None:
        self.runpod = runpod
        self.stager = stager
        self.job_id = job_id
        self._submitted: list[str] = []
        self._finished: set[str] = set()
        # submit_task runs in a worker thread the job can't stop: a shutdown cancels the awaiting coroutine while the
        # submit carries on. ``close`` waits for it, and a submit that returns after ``close`` cancels its own task.
        self._lock = threading.Condition()
        self._in_flight = 0
        self._closed = False

    def submit_task(self, **kwargs: Any) -> str:
        with self._lock:
            if self._closed:
                raise JobProcessingError("The editing job stopped before its task was sent")
            self._in_flight += 1
        try:
            try:
                task_id = self._send(kwargs)
            except RunPodError as exc:
                failure = _submit_failure(self.job_id, exc)
                if failure is exc:
                    raise  # unchanged, so its own cause (the network error) still shows it was busy
                raise failure from exc
        finally:
            with self._lock:
                self._in_flight -= 1
                self._lock.notify_all()
        with self._lock:
            self._submitted.append(task_id)
            late = self._closed
            if late:
                self._finished.add(task_id)  # cancelled here, so the job's clean-up doesn't cancel it again
        if late:
            # The job stopped while this submit was in flight: nobody will watch the task, so it must not run. Its
            # clean-up may already have run, before this submit's upload was recorded, so remove the sources here too.
            self.stager.cleanup()
            try:
                self.runpod.cancel(task_id)
                logger.info("Cancelled RunPod job %s, sent after its editing job had stopped", task_id)
            except Exception:
                logger.exception("Could not cancel RunPod job %s: it may still run and use GPU time", task_id)
        return task_id

    def _send(self, kwargs: dict[str, Any]) -> str:
        """Stage the job's source files and submit it to RunPod; return the task id."""
        for path_field, url_field in self._LINKS.items():
            path = kwargs.pop(path_field, None)
            if path:
                kwargs[url_field] = self.stager.stage(path)
        return self.runpod.submit_task(**kwargs)

    def close(self, timeout: float) -> bool:
        """Refuse new submits and wait up to ``timeout`` for one in flight; False if one is still running."""
        with self._lock:
            self._closed = True
            return self._lock.wait_for(lambda: self._in_flight == 0, timeout)

    def query_result(self, task_id: str) -> dict[str, Any]:
        return self.runpod.query_result(task_id)

    def live_workers(self) -> int | None:
        return self.runpod.live_workers()

    def download_audio(self, url: str) -> bytes:
        return self.runpod.download_audio(url)

    def finished(self, task_id: str) -> None:
        self._finished.add(task_id)

    def unfinished(self) -> list[str]:
        return [task_id for task_id in self._submitted if task_id not in self._finished]


class RemoteExtractionClient(RemoteEditClient):
    """A RunPod client for stems and MIDI jobs (``docker/handler.py`` ``run_extraction``).

    The worker's input is its own (``worker_task``, ``src_audio_url``, ``stem_urls``, ``bpm``), not ACE-Step's
    ``/release_task`` fields, so it is sent as given. ``src_audio_path`` and each of ``stem_paths`` are staged and
    become links, as an editing job's source does.
    """

    def _send(self, kwargs: dict[str, Any]) -> str:
        path = kwargs.pop("src_audio_path", None)
        if path:
            kwargs["src_audio_url"] = self.stager.stage(path)
        stem_paths = kwargs.pop("stem_paths", None)
        if stem_paths:
            kwargs["stem_urls"] = {label: self.stager.stage(stem) for label, stem in stem_paths.items()}
        return self.runpod.submit(kwargs)


class JobProcessor:
    """Background worker pool that processes queued jobs by ``job_type``.

    Each registered job_type maps to a handler; the built-in ``generate``
    handler runs ACE-Step generations. The ACE-Step client and storage backend
    are obtained through factories so tests can inject in-process doubles;
    production uses the real config-driven client and the configured storage
    backend.
    """

    def __init__(
        self,
        *,
        concurrency: int = 2,
        poll_interval: float = 1.0,
        poll_timeout: float = 600.0,
        ace_poll_interval: float = 2.0,
        stale_after: float | None = None,
        sweep_interval: float | None = None,
        heartbeat_interval: float = 30.0,
        client_factory: Callable[[], AceStepClient] | None = None,
        runpod_client_factory: Callable[[], RunPodClient] | None = None,
        source_stager_factory: Callable[[str], SourceStager] | None = None,
        runpod_timeout: float = 300.0,
        runpod_poll_interval: float = 5.0,
        runpod_queue_timeout: float = 900.0,
        runpod_queue_grace: float = 180.0,
        runpod_queue_check_interval: float = 60.0,
        mastering_orchestrator_factory: Callable[[], MasteringOrchestrator] | None = None,
        image_client_factory: Callable[[], ImageGenerationClient | None] | None = None,
        video_client_factory: Callable[[], VideoGenerationService | None] | None = None,
        storage_factory: Callable[[], StorageBackend] | None = None,
        ace_music_client_factory: Callable[[], AceMusicClient] | None = None,
        ace_music_concurrency: int = 1,
        ace_music_timeout: float = 1800.0,
        ace_music_poll_interval: float = 5.0,
        modal_client_factory: Callable[[], ModalClient] | None = None,
        modal_timeout: float = 900.0,
        modal_poll_interval: float = 5.0,
        modal_failover: bool = False,
        modal_models: frozenset[str] = frozenset(),
        modal_daily_job_cap: int = 40,
        runpod_primary_model: str | None = None,
        voice_training_root: str = VOICE_TRAINING_ROOT,
        handlers: dict[str, JobHandler] | None = None,
    ) -> None:
        self._concurrency = concurrency
        self._semaphore = asyncio.Semaphore(concurrency)
        # ACE Music (services/ace_music.py) runs on its own lane: its own claim loop and slots, so an ACE song waiting
        # at ACE (one at a time on a small top-up, no cancel) never holds a slot the other jobs share. None when ACE
        # Music is switched off: its jobs are then never claimed (and none are made, as the route refuses them).
        self._ace_client_factory = ace_music_client_factory
        self._ace_concurrency = ace_music_concurrency
        self._ace_semaphore = asyncio.Semaphore(ace_music_concurrency)
        self._ace_timeout = ace_music_timeout
        self._ace_music_poll_interval = ace_music_poll_interval
        # Modal, the backup song engine (tasks/modal_songs.py). None without a token: a job routed there then fails
        # as "temporarily unavailable" and is refunded (the route refuses new ones before the charge).
        self._modal_client_factory = modal_client_factory
        self._modal_timeout = modal_timeout
        self._modal_poll_interval = modal_poll_interval
        # The failover: a song RunPod can't take moves to Modal instead of failing (``_may_fail_over``).
        self._modal_failover = modal_failover
        self._modal_models = modal_models
        self._modal_daily_job_cap = modal_daily_job_cap
        self._runpod_primary_model = runpod_primary_model
        self._cap_logged_on: object = None
        self._poll_interval = poll_interval
        self._poll_timeout = poll_timeout
        self._ace_poll_interval = ace_poll_interval
        # Remote (RunPod) generation (US-11.2). The factory is None unless RunPod is
        # configured; a job routed to ``remote`` (US-11.1) without it fails loudly
        # rather than silently running locally. The remote poll interval defaults
        # higher than the local one to tolerate serverless cold starts.
        self._runpod_client_factory = runpod_client_factory
        self._source_stager_factory = source_stager_factory
        self._runpod_timeout = runpod_timeout
        self._runpod_poll_interval = runpod_poll_interval
        # A job left waiting in RunPod's queue because no worker can start (an empty account balance, no GPUs) is
        # failed well before ``runpod_timeout``: once ``/health`` shows no live worker on three checks in a row,
        # ``runpod_queue_check_interval`` apart and spanning at least ``runpod_queue_grace`` (throttling can clear
        # in minutes), or after ``runpod_queue_timeout`` in the queue whatever health says. A cold start keeps
        # its time: its worker shows as initializing.
        self._runpod_queue_timeout = runpod_queue_timeout
        self._runpod_queue_grace = runpod_queue_grace
        self._runpod_queue_check_interval = runpod_queue_check_interval
        # Mastering orchestrator (US-12.3). The factory builds the orchestrator
        # from the configured backends (Dolby/LANDR/Bakuage); None only when no
        # mastering credentials are set at all, in which case the mastering handler
        # fails a claimed job with a clear message rather than crashing.
        self._mastering_orchestrator_factory = mastering_orchestrator_factory
        # Cover-art generation (US-13.1). The factory yields the image client, or
        # None when no OpenAI key is set; the artwork handler then fails a claimed
        # job with a clear "not configured" message rather than crashing.
        self._image_client_factory = image_client_factory
        # Video generation (US-22.1). The factory yields the video client, or
        # None when no provider URL/key is set; the video handler then fails a
        # claimed job with a clear "not configured" message rather than crashing.
        self._video_client_factory = video_client_factory
        # A job whose worker has not heartbeated for this long is orphaned and the
        # startup sweep re-queues it — see _requeue_stale_jobs. The worker stamps
        # ``heartbeat_at`` every ``heartbeat_interval`` seconds while a handler
        # runs (#427), so a live sibling is never reclaimed however long its job
        # takes; the window only needs to dwarf the interval, and poll_timeout +
        # 300s does that with room for a stalled event loop.
        self._stale_after = stale_after if stale_after is not None else poll_timeout + 300.0
        # The sweep also re-runs this often while the processor is up (#502), so a job orphaned by a crashed
        # sibling is recovered without a restart. No sooner than the window, which a live worker always beats, and
        # at least a minute, so a tiny window can't turn the sweep into a busy loop.
        self._sweep_interval = sweep_interval if sweep_interval is not None else max(self._stale_after, 60.0)
        self._heartbeat_interval = heartbeat_interval
        self._client_factory = client_factory or _default_client_factory
        self._storage_factory = storage_factory or get_storage_backend
        # US-25.1: the local directory ACE-Step sees as its training root. The
        # references are written here so ACE-Step can scan them; its endpoints take
        # paths, not uploads.
        self._voice_training_root = voice_training_root
        # Handler registry keyed by job_type: only registered types are claimed
        # (and re-queued when stale), so jobs another deployment owns are left
        # alone. ``handlers`` lets callers add or override entries.
        self._handlers: dict[str, JobHandler] = {"generate": self._handle_generate}
        # What each job type makes, so a failure tells the musician which thing didn't finish (#339).
        self._families: dict[str, str] = {
            "generate": "generation",
            **dict.fromkeys(ITERATIVE_JOB_HANDLERS, "generation"),
            **dict.fromkeys(MASTERING_JOB_HANDLERS, "mastering"),
            **dict.fromkeys(VOICE_TRAINING_JOB_HANDLERS, "voice_training"),
            **dict.fromkeys(ARTWORK_JOB_HANDLERS, "artwork"),
            **dict.fromkeys(VIDEO_JOB_HANDLERS, "video"),
        }
        # Editing, extraction, and export handlers share the same ``(job, storage)``
        # contract, so all are adapted onto the registry the same way.
        for job_type, storage_handler in {
            **EDIT_JOB_HANDLERS,
            **EXPORT_JOB_HANDLERS,
            **STUDIO_JOB_HANDLERS,
        }.items():
            self._handlers[job_type] = partial(self._run_storage_handler, storage_handler)
        # Stems and MIDI, and the DAW pack built from them, run here or on the RunPod worker (``job.compute_target``),
        # so they get their own wrapper.
        for job_type, extraction_handler in {**EXTRACTION_JOB_HANDLERS, **DAW_EXPORT_JOB_HANDLERS}.items():
            self._handlers[job_type] = partial(self._run_extraction_handler, extraction_handler)
        # Iterative generation handlers (US-10.3) are generative: they need the
        # ACE-Step client and the poll loop in addition to storage, so they are
        # adapted through their own injecting wrapper.
        for job_type, iterative_handler in ITERATIVE_JOB_HANDLERS.items():
            self._handlers[job_type] = partial(self._run_iterative_handler, iterative_handler)
        # Mastering handlers (US-12.2 / US-12.3) need storage plus the mastering
        # orchestrator (which selects and falls back across Dolby/LANDR/Bakuage),
        # so they get their own injecting wrapper.
        for job_type, mastering_handler in MASTERING_JOB_HANDLERS.items():
            self._handlers[job_type] = partial(self._run_mastering_handler, mastering_handler)
        # Voice training (US-25.1) drives ACE-Step's LoRA endpoints directly, so it
        # needs storage plus the local ACE-Step base URL rather than a client object.
        for job_type, voice_handler in VOICE_TRAINING_JOB_HANDLERS.items():
            self._handlers[job_type] = partial(self._run_voice_training_handler, voice_handler)
        # Artwork handlers (US-13.1) need storage plus the image client, so they
        # get their own injecting wrapper like mastering.
        for job_type, artwork_handler in ARTWORK_JOB_HANDLERS.items():
            self._handlers[job_type] = partial(self._run_artwork_handler, artwork_handler)
        # Video handlers (US-22.1) need storage plus the video client, so they
        # get their own injecting wrapper like artwork.
        for job_type, video_handler in VIDEO_JOB_HANDLERS.items():
            self._handlers[job_type] = partial(self._run_video_handler, video_handler)
        if handlers:
            self._handlers.update(handlers)
        self._running = False
        self._worker_task: asyncio.Task[None] | None = None
        self._ace_worker_task: asyncio.Task[None] | None = None
        self._sweeper_task: asyncio.Task[None] | None = None
        self._active: set[asyncio.Task[None]] = set()

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        """Re-queue stale jobs, then launch the polling worker. Idempotent."""
        if self._running:
            return
        self._running = True
        await self._requeue_stale_jobs()
        self._worker_task = asyncio.create_task(self._run_worker())
        if self._ace_client_factory is not None:
            self._ace_worker_task = asyncio.create_task(self._run_worker(ace=True))
        self._sweeper_task = asyncio.create_task(self._sweep_periodically())
        logger.info("Job processor started (concurrency=%d)", self._concurrency)

    async def stop(self) -> None:
        """Stop polling and cancel any in-flight jobs, awaiting their unwind."""
        self._running = False
        for task in (self._worker_task, self._ace_worker_task, self._sweeper_task):
            if task is not None:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        self._worker_task = self._ace_worker_task = self._sweeper_task = None
        active = list(self._active)
        for task in active:
            task.cancel()
        if active:
            await asyncio.gather(*active, return_exceptions=True)
        self._active.clear()
        logger.info("Job processor stopped")

    # -- worker loop -------------------------------------------------------

    async def _run_worker(self, ace: bool = False) -> None:
        """Continuously claim and dispatch jobs, bounded by the semaphore: the shared one, or ACE Music's lane."""
        semaphore = self._ace_semaphore if ace else self._semaphore
        while self._running:
            # Acquire a slot *before* claiming: the claim flips status to
            # processing, so over-claiming would strand jobs with no worker.
            # acquire() returns holding a permit, or raises (e.g. on cancellation)
            # holding none — so a raise here leaks nothing. The path from here to
            # the try below is synchronous, so the permit is never held across an
            # unguarded suspension point; the finally then releases it on every
            # path that doesn't hand it to a job task.
            await semaphore.acquire()
            slot_held = True
            try:
                if not self._running:
                    break
                try:
                    job = await self._claim_next_job(ace=ace)
                except Exception:  # pragma: no cover - defensive: keep the loop alive
                    logger.exception("Failed to claim next job")
                    job = None
                if job is None:
                    # Release before the idle backoff so a freed slot stays usable.
                    semaphore.release()
                    slot_held = False
                    await asyncio.sleep(self._poll_interval)
                    continue
                task = asyncio.create_task(self._process_and_release(job, semaphore))
                self._active.add(task)
                task.add_done_callback(self._active.discard)
                slot_held = False  # ownership of the permit passes to the job task
            finally:
                if slot_held:
                    semaphore.release()

    async def _sweep_periodically(self) -> None:
        """Re-run the stale-job sweep every ``sweep_interval`` while the processor is up (#502)."""
        while self._running:
            await asyncio.sleep(self._sweep_interval)
            try:
                await self._requeue_stale_jobs()
            except Exception:  # keep sweeping: one failed pass must not end recovery for the process's lifetime
                logger.exception("Periodic stale-job sweep failed")

    async def _process_and_release(self, job: Job, semaphore: asyncio.Semaphore | None = None) -> None:
        try:
            await self._process_job(job)
        finally:
            (semaphore or self._semaphore).release()

    # -- job discovery -----------------------------------------------------

    async def _claim_next_job(self, ace: bool = False) -> Job | None:
        """Atomically claim the next queued job, or return None if there are none.

        Enterprise accounts' jobs go first (#695), then the oldest. A job queued before #695 has no ``priority``,
        which sorts after both.

        ``find_one_and_update`` is atomic at the document level, so two workers
        racing for the same job are serialised by MongoDB — exactly one wins.
        """
        collection = database.get_database()[Job.Settings.name]
        if ace:
            # ACE's slots are counted from the jobs collection too, so another API process's ACE song counts. Two
            # processes racing past this check both send; ACE answers the second with 429, which only waits.
            running = await collection.count_documents(
                {"status": JobStatus.PROCESSING.value, "compute_target": ace_music.COMPUTE_TARGET}
            )
            if running >= self._ace_concurrency:
                return None
            lane: dict[str, Any] = {"compute_target": ace_music.COMPUTE_TARGET}
        else:
            lane = {"compute_target": {"$ne": ace_music.COMPUTE_TARGET}}
        now = utcnow()
        doc = await collection.find_one_and_update(
            {"status": JobStatus.QUEUED.value, "job_type": {"$in": list(self._handlers)}, **lane},
            {"$set": {"status": JobStatus.PROCESSING.value, "started_at": now, "heartbeat_at": now}},
            sort=[("priority", DESCENDING), ("created_at", ASCENDING)],
            return_document=ReturnDocument.AFTER,
        )
        if doc is None:
            return None
        # Re-load through Beanie so the rest of the pipeline works with a typed
        # Job (and its update helpers) rather than a raw BSON dict.
        job = await Job.get(doc["_id"])
        if job is None:  # pragma: no cover - claimed doc deleted out from under us
            logger.error("Claimed job %s vanished before reload; skipping", doc["_id"])
        return job

    async def _requeue_stale_jobs(self) -> None:
        """Reset *stale* ``processing`` jobs back to ``queued``: on startup, then every ``sweep_interval``.

        A ``processing`` job whose ``heartbeat_at`` is older than ``stale_after``
        is orphaned: the worker that claimed it crashed or was cancelled, since a
        live worker re-stamps the heartbeat every ``heartbeat_interval``. Re-queue
        only those so they are retried rather than stranded. Keying on the
        heartbeat rather than ``started_at`` (#427) keeps this safe when more than
        one API process runs: a job a sibling is actively working is never
        reclaimed, no matter how long its handler has been running.
        """
        collection = database.get_database()[Job.Settings.name]
        cutoff = utcnow() - timedelta(seconds=self._stale_after)
        result = await collection.update_many(
            {
                "status": JobStatus.PROCESSING.value,
                "job_type": {"$in": list(self._handlers)},
                "$or": [
                    {"heartbeat_at": {"$lt": cutoff}},
                    # No heartbeat: a claim from before the field existed. Fall back
                    # to ``started_at``; missing/None there is a partial claim — stale.
                    {"heartbeat_at": None, "started_at": {"$not": {"$gte": cutoff}}},
                ],
            },
            {"$set": {"status": JobStatus.QUEUED.value, "started_at": None, "heartbeat_at": None}},
        )
        if result.modified_count:
            logger.info("Re-queued %d stale processing job(s)", result.modified_count)

    # -- single-job processing --------------------------------------------

    async def _process_job(self, job: Job) -> None:
        """Dispatch one claimed job to its handler, recording success or failure.

        Cancellation (graceful shutdown) is re-raised, leaving the job in
        ``processing`` so the next startup re-queues it. Any other error is
        captured on the job as ``failed`` with its message. The claim query
        filters on registered types, so the handler lookup cannot miss.
        """
        heartbeat = asyncio.create_task(self._heartbeat(job))
        try:
            handler = self._handlers[job.job_type]
            result = await handler(job)
            await self._mark_completed(job, result)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - any failure must land on the job record
            logger.exception("Job %s failed", job.id)
            await self._mark_failed(job, failure_message(self._families.get(job.job_type, ""), exc), str(exc))
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)

    async def _heartbeat(self, job: Job) -> None:
        """Re-stamp ``heartbeat_at`` until cancelled, so the job never reads as stale (#427)."""
        collection = database.get_database()[Job.Settings.name]
        while True:
            await asyncio.sleep(self._heartbeat_interval)
            try:
                await collection.update_one({"_id": job.id}, {"$set": {"heartbeat_at": utcnow()}})
            except Exception:  # pragma: no cover - a missed beat is not a failed job
                logger.exception("Heartbeat for job %s failed", job.id)

    async def _run_storage_handler(self, storage_handler: Any, job: Job) -> dict[str, Any]:
        """Adapt a ``(job, storage) -> result`` handler (editing/extraction) to the registry."""
        return await storage_handler(job, self._storage_factory())

    async def _run_iterative_handler(self, iterative_handler: Any, job: Job) -> dict[str, Any]:
        """Adapt an iterative handler (US-10.3), injecting storage, the engine client and the poll loop.

        A job routed to RunPod gets a client that stages each source song in the bucket and hands the worker a link
        (``services/source_staging.py``), RunPod's poll cadence and budget, and a cancel at RunPod for any task it
        stops waiting for. The staged sources are deleted however the job ends: completed, failed, timed out, or
        cancelled by a shutdown (the sweeper then re-queues the job, and the next run stages afresh).
        """
        if job.compute_target != "remote":
            return await iterative_handler(
                job,
                storage=self._storage_factory(),
                client=self._client_factory(),
                poll=self._poll_until_complete,
            )
        if self._runpod_client_factory is None:
            raise JobProcessingError("Editing job routed to remote compute but RunPod is not configured")
        if self._source_stager_factory is None:
            raise JobProcessingError("Editing job routed to remote compute but source staging is not configured")
        client = RemoteEditClient(self._runpod_client_factory(), self._source_stager_factory(str(job.id)), job.id)
        async with self._remote_session(job, client) as poll:
            return await iterative_handler(job, storage=self._storage_factory(), client=client, poll=poll)

    async def _run_extraction_handler(self, extraction_handler: Any, job: Job) -> dict[str, Any]:
        """Adapt a stems or MIDI handler: run it here, or on the RunPod worker when the job was routed there.

        A job routed to the worker gets a :class:`RemoteExtraction` with the same staging, poll budget, cancel and
        clean-up as an editing job sent there.
        """
        if job.compute_target != "remote":
            return await extraction_handler(job, self._storage_factory())
        if self._runpod_client_factory is None:
            raise JobProcessingError("Stems or MIDI job routed to remote compute but RunPod is not configured")
        if self._source_stager_factory is None:
            raise JobProcessingError("Stems or MIDI job routed to remote compute but source staging is not configured")
        client = RemoteExtractionClient(self._runpod_client_factory(), self._source_stager_factory(str(job.id)), job.id)
        async with self._remote_session(job, client) as poll:
            return await extraction_handler(job, self._storage_factory(), remote=RemoteExtraction(client, poll))

    @contextlib.asynccontextmanager
    async def _remote_session(self, job: Job, client: RemoteEditClient) -> AsyncIterator[Any]:
        """Yield the poll for tasks sent through ``client``; on the way out, stop and clean up whatever is left.

        The poll uses RunPod's cadence and budget and watches for a queue no worker can take.
        """

        async def poll(remote: RemoteEditClient, task_id: str) -> dict[str, Any]:
            result = await self._poll_until_complete(
                remote,
                task_id,
                poll_interval=self._runpod_poll_interval,
                timeout=self._runpod_timeout,
                watch_queue=True,
            )
            remote.finished(task_id)
            return result

        try:
            yield poll
        finally:
            # A submit still in flight (a shutdown cancels the wait, not the thread) is let finish first, so its task
            # is known and cancelled rather than left running with its source deleted; one that outlasts the grace
            # cancels itself when it returns. A task given up on (timeout, error, shutdown) may still be queued at
            # RunPod: cancel it, or it can start later and spend GPU time on a job already failed and refunded. Then
            # remove the staged sources.
            if not await asyncio.to_thread(client.close, _SUBMIT_GRACE_SECONDS):
                logger.error(
                    "A RunPod submit for job %s outlasted the grace; it cancels its task when it returns", job.id
                )
            for task_id in client.unfinished():
                await self._cancel_remote(client.runpod, task_id)
            await asyncio.to_thread(client.stager.cleanup)

    async def _run_mastering_handler(self, mastering_handler: Any, job: Job) -> dict[str, Any]:
        """Adapt a mastering handler (US-12.2/US-12.3), injecting storage and the orchestrator."""
        if self._mastering_orchestrator_factory is None:
            raise JobProcessingError(
                "Mastering is not configured: this processor has no mastering orchestrator factory"
            )
        orchestrator = self._mastering_orchestrator_factory()
        return await mastering_handler(job, storage=self._storage_factory(), orchestrator=orchestrator)

    async def _run_artwork_handler(self, artwork_handler: Any, job: Job) -> dict[str, Any]:
        """Adapt an artwork handler (US-13.1), injecting storage and the image client."""
        client = self._image_client_factory() if self._image_client_factory is not None else None
        if client is None:
            raise JobProcessingError(
                "Artwork generation is not configured: set ACEMUSIC_API_OPENAI_API_KEY to enable it."
            )
        return await artwork_handler(job, storage=self._storage_factory(), client=client)

    async def _run_video_handler(self, video_handler: Any, job: Job) -> dict[str, Any]:
        """Adapt a video handler (US-22.1), injecting storage and the video client."""
        client = self._video_client_factory() if self._video_client_factory is not None else None
        if client is None:
            raise JobProcessingError(
                "Video generation is not configured: set ACEMUSIC_API_VIDEO_API_URL "
                "and ACEMUSIC_API_VIDEO_API_KEY to enable it."
            )
        return await video_handler(job, storage=self._storage_factory(), client=client)

    async def _run_voice_training_handler(self, voice_handler: Any, job: Job) -> dict[str, Any]:
        """Adapt a voice-training handler (US-25.1), injecting storage and the
        ACE-Step base URL. Training runs against whatever ``local_url`` points at —
        the same server generation already uses, so there is no second target to
        configure."""
        # The training endpoints live on the same ACE-Step server generation already
        # uses, so the base URL comes from the existing client factory rather than a
        # second setting that could drift out of step with it.
        return await voice_handler(
            job,
            storage=self._storage_factory(),
            base_url=self._client_factory().base_url,
            training_root=self._voice_training_root,
        )

    async def _handle_generate(self, job: Job) -> dict[str, Any]:
        """Run a generation job — locally via ACE-Step or remotely via RunPod.

        US-11.1 records the routing decision on ``job.compute_target``; US-11.2 acts
        on it here. The two backends share an interface (``submit_task`` /
        ``query_result`` / ``download_audio``) and the normalised result shape, so
        only the client and the poll cadence/timeout differ between them.
        """
        if job.compute_target == ace_music.COMPUTE_TARGET:
            return await self._handle_ace(job)
        if job.compute_target == modal_songs.COMPUTE_TARGET:
            return await self._handle_modal(job)
        try:
            return await self._handle_engine(job)
        except _MoveToModal as move:
            if not await modal_songs.take_place(self._modal_daily_job_cap):
                self._log_cap_reached()
                raise move.failure from move.__cause__
            await job.set(
                {
                    Job.compute_target: modal_songs.COMPUTE_TARGET,
                    Job.failover_from: job.compute_target,
                    Job.failover_at: utcnow(),
                }
            )
            logger.warning("Job %s moved to Modal: RunPod couldn't take it", job.id)
            return await self._handle_modal(job)

    async def _handle_engine(self, job: Job) -> dict[str, Any]:
        """A song on our own engine: ACE-Step here, or RunPod. Raises :class:`_MoveToModal` when RunPod can't take
        it and the failover may move it."""
        params = dict(job.input_params or {})
        # "remote" is the Job.compute_target literal the routing engine (US-11.1) writes.
        remote = job.compute_target == "remote"
        if remote:
            if self._runpod_client_factory is None:
                raise JobProcessingError("Job routed to remote compute but RunPod is not configured")
            client: AceStepClient | RunPodClient = self._runpod_client_factory()
            poll_interval, timeout, backend = self._runpod_poll_interval, self._runpod_timeout, "RunPod"
        else:
            client = self._client_factory()
            poll_interval, timeout, backend = self._ace_poll_interval, self._poll_timeout, "ACE-Step"

        # US-25.4: the LoRA is host-wide state, so the adapter is set and held for the
        # whole run — a job sharing the host must not inherit another job's voice.
        # RunPod has no LoRA endpoints, hence no base_url to set one on.
        async with active_voice(None if remote else client.base_url, await resolve_weights(job)):
            submit_call = partial(client.submit_task, **self._build_submit_kwargs(params))
            if remote:
                # Shielded: a shutdown during the submit can't stop the request already in flight, so it is let
                # finish, and a job RunPod accepted is cancelled rather than left running unwatched. A local
                # submit is not shielded: one that hasn't started yet is dropped with the job, as before.
                submit = asyncio.ensure_future(asyncio.to_thread(submit_call))
                try:
                    task_id = await asyncio.shield(submit)
                except asyncio.CancelledError:
                    await self._cancel_submitted(client, submit)
                    raise
                except RunPodError as exc:
                    failure = _submit_failure(job.id, exc)
                    if failure is exc:
                        raise  # unchanged, so its own cause (the network error) still shows it was busy
                    if isinstance(failure, ComputeRefusedError) and await self._may_fail_over(job, params):
                        raise _MoveToModal(failure) from exc  # nothing was accepted, so there is nothing to cancel
                    raise failure from exc
            else:
                task_id = await asyncio.to_thread(submit_call)
            try:
                result = await self._poll_until_complete(
                    client, task_id, poll_interval=poll_interval, timeout=timeout, watch_queue=remote
                )
            except ComputeRefusedError as refused:
                # No worker could take it. Moved to Modal if the failover may move it and RunPod didn't take it in
                # the meantime; otherwise cancelled and failed, refunded, as before.
                if not (remote and await self._may_fail_over(job, params)):
                    if remote:
                        await self._cancel_remote(client, task_id)
                    raise
                try:
                    result = await self._runpod_kept(client, task_id, poll_interval, timeout)
                except BaseException:
                    await self._cancel_remote(client, task_id)
                    raise
                if result is None:
                    raise _MoveToModal(refused) from None
            except BaseException:
                # Given up on (timeout, a status error, shutdown): the job may still be queued at RunPod. Cancel it,
                # or it can start later, spend GPU time, and produce a song for a job already failed and refunded.
                if remote:
                    await self._cancel_remote(client, task_id)
                raise
        timing = _runpod_timing(job, task_id, result) if remote else None
        if result.get("status") == "failed":
            raise JobProcessingError(result.get("error") or f"{backend} generation failed")

        audio_urls = result.get("audio_urls") or []
        if not audio_urls:
            raise JobProcessingError(f"{backend} completed but returned no audio")

        clip_ids = await self._store_clips(job, params, client, audio_urls)
        return {"clip_ids": clip_ids, **({"runpod": timing} if timing else {})}

    async def _handle_ace(self, job: Job) -> dict[str, Any]:
        """An ACE Music request (tasks/ace_music.py): its songs are stored like our others.

        A request for several songs that fails after some were made keeps those songs and their price
        (``Job.kept_credits``, as the DAW pack does), and the failure refund returns the rest. Stopped instead (a
        shutdown), it stores nothing, since the job is requeued and its saved task ids bring the songs back.
        """
        if self._ace_client_factory is None:
            raise JobProcessingError("Job routed to ACE Music but ACE Music is not configured")
        client = self._ace_client_factory()
        params = dict(job.input_params or {})
        storage = self._storage_factory()
        stored: list[tuple[Clip, str]] = []

        async def store_clip(data: bytes, fmt: str, sha256: str, clip_id: PydanticObjectId) -> Clip:
            path = f"{job.user_id}/{job.workspace_id}/clips/{clip_id}.{fmt}"
            await asyncio.to_thread(storage.upload, path, data)
            clip = self._build_clip(job, params, clip_id, path, fmt, self._measured_duration(data))
            clip.content_sha256 = sha256
            await clip.insert()
            stored.append((clip, path))
            return clip

        try:
            return await run_ace_job(
                job, client, store_clip, poll_interval=self._ace_music_poll_interval, timeout=self._ace_timeout
            )
        except Exception:
            # Every song stored for this job, before a restart too, is the musician's to keep, at its price.
            recorded = [PydanticObjectId(entry["clip_id"]) for entry in job.provider_clips or []]
            delivered = await Clip.find(In(Clip.id, recorded)).count() if recorded else 0
            if delivered:
                await job.set({Job.kept_credits: credits_service.ACE_SONG_COST * delivered})
            raise
        except BaseException:
            await self._rollback_clips(storage, stored)
            raise

    async def _may_fail_over(self, job: Job, params: dict[str, Any]) -> bool:
        """Whether a song RunPod can't take may move to Modal: the failover is on, it is a song (not a sound), and its
        model is one Modal has. The move itself takes one of today's places (``_handle_generate``); over the cap the
        song fails as before."""
        if not self._modal_failover or self._modal_client_factory is None:
            return False
        if job.job_type != "generate" or (params.get("mode") or "song") != "song" or params.get("voice_model_id"):
            return False
        model = params.get("model") or self._runpod_primary_model
        if model not in self._modal_models:
            logger.warning("Job %s not moved to Modal: its model %s isn't loaded there", job.id, model)
            return False
        return True

    def _log_cap_reached(self) -> None:
        """Logged at error level once a day: songs RunPod can't take fail, refunded, while Modal's cap is reached."""
        today = utcnow().date()
        if self._cap_logged_on != today:
            self._cap_logged_on = today
            logger.error(
                "Modal's daily cap (%d songs) is reached: songs RunPod can't take fail, refunded",
                self._modal_daily_job_cap,
            )

    async def _runpod_kept(
        self, client: RunPodClient, task_id: str, poll_interval: float, timeout: float
    ) -> dict[str, Any] | None:
        """Hand a song RunPod couldn't take over to Modal without making it twice: None only when RunPod has let it go,
        or RunPod's result when it keeps the song.

        A queued task is cancelled, then read once more. It is let go only when that read shows it ended (cancelled,
        failed or timed out); one that finished in between is used. A task a worker is running, or one whose cancel
        isn't confirmed (still queued or running, or unreadable), is kept on RunPod and polled to the end."""
        try:
            latest = await asyncio.to_thread(client.query_result, task_id)
        except RunPodError:
            latest = {"status": "pending", "queued": True}
        if latest.get("status") == "completed":
            return latest
        if latest.get("status") == "pending" and not latest.get("queued"):
            logger.warning("RunPod job %s started as it was being moved: kept on RunPod", task_id)
            return await self._keep_on_runpod(client, task_id, poll_interval, timeout)
        await self._cancel_remote(client, task_id)
        try:
            after = await asyncio.to_thread(client.query_result, task_id)
        except RunPodError:
            after = {"status": "unreadable"}
        if after.get("status") == "completed":
            return after
        if after.get("status") == "failed":
            return None
        logger.error("RunPod job %s not confirmed cancelled (%s): kept on RunPod", task_id, after.get("status"))
        return await self._keep_on_runpod(client, task_id, poll_interval, timeout)

    async def _keep_on_runpod(
        self, client: RunPodClient, task_id: str, poll_interval: float, timeout: float
    ) -> dict[str, Any]:
        """Poll a task kept on RunPod to the end, with no queue watch; given up on, it is cancelled."""
        try:
            return await self._poll_until_complete(
                client, task_id, poll_interval=poll_interval, timeout=timeout, watch_queue=False
            )
        except BaseException:
            await self._cancel_remote(client, task_id)
            raise

    async def _handle_modal(self, job: Job) -> dict[str, Any]:
        """A song on Modal (tasks/modal_songs.py). Anything stored before a later failure is rolled back."""
        if self._modal_client_factory is None:
            logger.error("Job %s routed to Modal, but Modal has no token: failed and refunded", job.id)
            raise ComputeRefusedError()
        client = self._modal_client_factory()
        params = dict(job.input_params or {})
        storage = self._storage_factory()
        stored: list[tuple[Clip, str]] = []

        async def store_clip(data: bytes, fmt: str, clip_id: PydanticObjectId) -> Clip:
            path = f"{job.user_id}/{job.workspace_id}/clips/{clip_id}.{fmt}"
            clip = self._build_clip(job, params, clip_id, path, fmt, self._measured_duration(data))
            await store_uploaded_clip(storage, clip, data)
            stored.append((clip, path))
            return clip

        try:
            clip_ids = await run_modal_job(
                job,
                client,
                self._build_submit_kwargs(params),
                store_clip,
                poll_interval=self._modal_poll_interval,
                timeout=self._modal_timeout,
            )
        except BaseException:
            await self._rollback_clips(storage, stored)
            raise
        return {"clip_ids": clip_ids}

    @classmethod
    async def _cancel_submitted(cls, client: RunPodClient, submit: asyncio.Future) -> None:
        """On shutdown during a submit: wait (briefly) for RunPod's answer, and cancel the job if it was accepted."""
        try:
            task_id = await asyncio.wait_for(submit, _SUBMIT_GRACE_SECONDS)
        except asyncio.TimeoutError:
            logger.error("RunPod submit still unanswered at shutdown: a job it accepts will run unwatched")
            return
        except Exception:
            return  # the submit failed: there is no job to cancel
        await cls._cancel_remote(client, task_id)

    @staticmethod
    async def _cancel_remote(client: RunPodClient, task_id: str) -> None:
        """Cancel a RunPod job the API has stopped waiting for. A failed cancel is logged loudly, never raised:
        the job's own failure is what the caller reports.

        On shutdown this holds ``stop()`` up on purpose, for at most the cancel request's own timeout (10 s), plus up
        to ``_SUBMIT_GRACE_SECONDS`` when the shutdown came mid-submit: an uncancelled job would spend GPU time on a
        song that has already been failed and refunded."""
        try:
            await asyncio.to_thread(client.cancel, task_id)
            logger.info("Cancelled RunPod job %s after the API stopped waiting for it", task_id)
        except Exception:
            logger.exception("Could not cancel RunPod job %s: it may still run and use GPU time", task_id)

    async def _poll_until_complete(
        self,
        client: AceStepClient | RunPodClient,
        task_id: str,
        *,
        poll_interval: float | None = None,
        timeout: float | None = None,
        watch_queue: bool = False,
    ) -> dict[str, Any]:
        """Poll query_result until the task reaches a terminal state or times out.

        ``poll_interval``/``timeout`` default to the local ACE-Step cadence so
        existing callers (the iterative handlers) keep their behaviour; the remote
        path passes RunPod's longer cadence/budget, and ``watch_queue`` to fail a job no
        worker can take (:class:`ComputeRefusedError`) instead of waiting out the budget.
        """
        interval = poll_interval if poll_interval is not None else self._ace_poll_interval
        budget = timeout if timeout is not None else self._poll_timeout
        start = time.monotonic()
        last_check: float | None = None
        no_workers: list[float] = []  # when each check in the current run of "no live worker" was made
        while True:
            result = await asyncio.to_thread(client.query_result, task_id)
            if result.get("status") in _TERMINAL_STATES:
                return result
            now = time.monotonic()
            if watch_queue and result.get("queued"):
                if now - start > self._runpod_queue_timeout:
                    logger.warning("RunPod job %s still queued after %.0fs: failing it", task_id, now - start)
                    raise ComputeRefusedError()
                if last_check is None or now - last_check >= self._runpod_queue_check_interval:
                    last_check = now
                    live = await asyncio.to_thread(client.live_workers)
                    # Unreadable health says nothing either way, so it ends the run like a live worker does.
                    no_workers = no_workers + [now] if live == 0 else []
                    if len(no_workers) >= 3 and no_workers[-1] - no_workers[0] >= self._runpod_queue_grace:
                        logger.warning(
                            "RunPod job %s queued with no live worker on %d checks over %.0fs: failing it",
                            task_id,
                            len(no_workers),
                            no_workers[-1] - no_workers[0],
                        )
                        raise ComputeRefusedError()
            else:
                no_workers = []
            if now - start > budget:
                raise JobProcessingError(f"Timed out after {budget:.0f}s waiting for task {task_id}")
            await asyncio.sleep(interval)

    async def _store_clips(
        self,
        job: Job,
        params: dict[str, Any],
        client: AceStepClient | RunPodClient,
        audio_urls: list[str],
    ) -> list[str]:
        """Download each result, store it, and create its Clip record.

        A failure partway through (download/upload/insert error on a later clip)
        rolls back the clips and files already written, so a job that ends up
        ``failed`` never leaves orphaned ``Clip`` rows or storage objects behind.
        """
        storage = self._storage_factory()
        fmt = params.get("format") or "wav"
        clip_ids: list[str] = []
        stored: list[tuple[Clip, str]] = []
        try:
            for url in audio_urls:
                data = await asyncio.to_thread(client.download_audio, url)
                clip_id = PydanticObjectId()
                path = f"{job.user_id}/{job.workspace_id}/clips/{clip_id}.{fmt}"
                await asyncio.to_thread(storage.upload, path, data)
                clip = self._build_clip(job, params, clip_id, path, fmt, self._measured_duration(data))
                await clip.insert()
                stored.append((clip, path))
                clip_ids.append(str(clip_id))
        except Exception:
            await self._rollback_clips(storage, stored)
            raise
        return clip_ids

    @staticmethod
    async def _rollback_clips(storage: StorageBackend, stored: list[tuple[Clip, str]]) -> None:
        """Best-effort cleanup of clips/files written before a mid-batch failure."""
        for clip, path in stored:
            try:
                await clip.delete()
            except Exception:  # pragma: no cover - cleanup is best-effort
                logger.exception("Failed to delete orphaned clip %s during rollback", clip.id)
            try:
                await asyncio.to_thread(storage.delete, path)
            except Exception:  # pragma: no cover - cleanup is best-effort
                logger.exception("Failed to delete orphaned storage object %s during rollback", path)

    @staticmethod
    def _build_submit_kwargs(params: dict[str, Any]) -> dict[str, Any]:
        """Map persisted job params onto ``AceStepClient.submit_task`` kwargs."""
        kwargs: dict[str, Any] = {"prompt": params.get("prompt", "")}
        if params.get("duration") is not None:
            kwargs["audio_duration"] = params["duration"]
        if params.get("format") is not None:
            kwargs["format"] = params["format"]
        for field in _SUBMIT_FIELDS:
            if field in params:
                kwargs[field] = params[field]
        return kwargs

    @staticmethod
    def _clip_title(params: dict[str, Any]) -> str | None:
        """The user's title, else the first line with words in the prompt, style or lyrics (section tags dropped)."""
        if params.get("title"):
            return params["title"]
        text = _first_worded_line(params.get(field) or "" for field in ("prompt", "style", "lyrics"))
        return None if text is None else _shorten_title(text)

    @staticmethod
    def _measured_duration(data: bytes) -> float | None:
        """The audio's real length in seconds, or None when mutagen cannot read it."""
        try:
            return get_duration(io.BytesIO(data))
        except Exception:  # a probe failure must not fail the job; the requested duration stands in
            logger.debug("Could not measure generated audio duration", exc_info=True)
            return None

    @staticmethod
    def _build_clip(
        job: Job,
        params: dict[str, Any],
        clip_id: PydanticObjectId,
        path: str,
        fmt: str,
        duration: float | None = None,
    ) -> Clip:
        """Construct a Clip from a job's params (id pre-assigned to match the path)."""
        # ``duration`` is the audio's measured length; the requested one stands in when it couldn't be read.
        # bpm may be the literal "auto"; Clip.bpm is an int, so persist only ints.
        bpm = params.get("bpm")
        style = params.get("style")
        return Clip(
            id=clip_id,
            user_id=job.user_id,
            workspace_id=job.workspace_id,
            file_path=path,
            title=JobProcessor._clip_title(params),
            format=fmt,
            duration=duration or params.get("duration"),
            bpm=bpm if isinstance(bpm, int) else None,
            key=params.get("key"),
            style_tags=[style] if isinstance(style, str) and style else [],
            lyrics=params.get("lyrics"),
            vocal_language=params.get("vocal_language"),
            model=params.get("model"),
            seed=params.get("seed"),
            inference_steps=params.get("inference_steps"),
            generation_mode=params.get("mode"),
            moderation_flags=params.get("moderation_flags", []),
        )

    # -- status transitions ------------------------------------------------

    async def _mark_completed(self, job: Job, result: dict[str, Any]) -> None:
        await job.set(
            {
                Job.status: JobStatus.COMPLETED,
                Job.result: result,
                Job.completed_at: utcnow(),
            }
        )

    async def _mark_failed(self, job: Job, error: str, detail: str | None = None) -> None:
        try:
            await job.set(
                {
                    Job.status: JobStatus.FAILED,
                    Job.error: error,
                    Job.error_detail: detail,
                    Job.completed_at: utcnow(),
                }
            )
        except Exception:  # pragma: no cover - last-ditch; never crash the worker
            logger.exception("Failed to record failure for job %s", job.id)
            # The status write is what makes the refund safe to attempt (it is
            # gated on FAILED, and its idempotency rests on the ledger, not on
            # this call happening exactly once). If it did not land, do not pay.
            return

        # US-26.1: nobody should keep paying for work that did not happen. This is
        # the single place every job type converges on, so it needs no per-handler
        # wiring — and it refunds only what is still owed, so the handlers that
        # already returned their own partial work are not paid twice.
        try:
            await credits_service.refund_failed_job(job)
        except Exception:  # pragma: no cover - a refund must never mask the failure
            logger.exception("Failed to refund credits for failed job %s", job.id)
