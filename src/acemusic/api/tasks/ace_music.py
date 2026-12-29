"""Running an ACE Music request (``compute_target="ace"``): submit, poll, download, store.

The job processor runs these on their own worker lane (:class:`JobProcessor`), so a slow or stuck ACE task holds
only ACE's slot, never one of the slots other jobs share.

* **Submitting:** each song is one ACE task, sent with the idempotency key ``job-<id>-<n>``. ACE then returns the
  task it already has for a resent request rather than making and charging another. Its task id is saved on the job
  (``Job.provider_task_ids``) as soon as ACE accepts it, so a job requeued after a restart resumes those tasks.
* **429** (ACE's slot is taken, or it is busy) means "not yet": the job waits ``retry_after`` and sends the same
  request again, until its time runs out. Nothing is charged for a 429.
* **Polling:** every ``poll_interval`` seconds, as ACE asks, within ``timeout`` from the start of the run. ACE has no
  cancel, so a task given up on may still finish and be charged; its id is logged at error level so it can be
  collected (ACE keeps it for 7 days).
* **Storing:** each song's clip id is saved on the job (``Job.provider_clips``) before the clip is stored. A requeued
  job reuses a clip that is there, and stores a missing one under the same id, so a crash never stores a song twice.
* **Downloading:** each song is downloaded as soon as it succeeds and stored with our others. ACE's links are never
  stored or shown: anyone holding one can download the file. A failed download is retried before the job fails.
* **Failing:** an account problem (balance out, key refused, model not enabled) is logged at error level, which
  alerts. Any failure fails the job, and the failure refund returns the credits.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from beanie import PydanticObjectId

from acemusic.ace_music_client import AceMusicClient, AceMusicError, audio_format, song_links

from ..models import Clip, Job
from ..services import ace_music
from .common import JobProcessingError

logger = logging.getLogger(__name__)

_DOWNLOAD_TRIES = 3
_DOWNLOAD_BACKOFF = 2.0
#: The longest a 429 or a retryable error makes a submit wait before it tries again.
_MAX_WAIT = 30.0

#: ``store_clip(data, fmt, sha256, clip_id)``: upload one song and insert its clip under ``clip_id``.
StoreClip = Callable[[bytes, str, str, PydanticObjectId], Awaitable[Clip]]


def idempotency_key(job: Job, n: int) -> str:
    return f"job-{job.id}-{n}"


def _account_alert(job: Job, exc: AceMusicError) -> None:
    if exc.account_problem:
        # Every ACE request fails until someone acts (tops up, replaces the key, enables the model): say so loudly.
        logger.error("ACE Music account problem on job %s: %s %s", job.id, exc.status, exc.code or exc.type)


async def _submit(client: AceMusicClient, job: Job, n: int, params: dict, deadline: float) -> str:
    """Submit song ``n``, waiting out 429s and retryable errors until ``deadline``."""
    key = idempotency_key(job, n)
    while True:
        try:
            return await asyncio.to_thread(client.submit, params, idempotency_key=key)
        except AceMusicError as exc:
            if not (exc.rate_limited or exc.retryable or exc.status == 409):
                _account_alert(job, exc)
                raise JobProcessingError(f"ACE Music refused the song: {exc}") from None
            wait = min(exc.retry_after or 5.0, _MAX_WAIT)
            if time.monotonic() + wait > deadline:
                raise JobProcessingError("Timed out waiting for ACE Music to take the song") from None
            await asyncio.sleep(wait)


async def _poll(client: AceMusicClient, job: Job, task_id: str, poll_interval: float, deadline: float) -> dict:
    """Poll ``task_id`` until it succeeds or fails, or ``deadline`` passes."""
    while True:
        try:
            task = await asyncio.to_thread(client.get_task, task_id)
        except AceMusicError as exc:
            if not (exc.retryable or exc.rate_limited):
                _account_alert(job, exc)
                raise JobProcessingError(f"Couldn't read the ACE Music task: {exc}") from None
            task = {"status": "unknown"}
        state = task.get("status")
        if state == "succeeded":
            return task
        if state == "failed":
            error = task.get("error") or {}
            raise JobProcessingError(f"ACE Music couldn't make the song: {error.get('message') or 'failed'}")
        if time.monotonic() + poll_interval > deadline:
            # No cancel at ACE: the task may still finish and be charged. Its id lets it be collected for 7 days.
            logger.error("Gave up on ACE Music task %s for job %s; it may still finish at ACE", task_id, job.id)
            raise JobProcessingError("Timed out waiting for ACE Music")
        await asyncio.sleep(poll_interval)


async def _download(client: AceMusicClient, url: str) -> bytes:
    for attempt in range(1, _DOWNLOAD_TRIES + 1):
        try:
            return await asyncio.to_thread(client.download, url)
        except AceMusicError:
            if attempt == _DOWNLOAD_TRIES:
                raise JobProcessingError("Couldn't download the song from ACE Music") from None
            await asyncio.sleep(_DOWNLOAD_BACKOFF * attempt)
    raise AssertionError("unreachable")  # pragma: no cover


async def run_ace_job(
    job: Job,
    client: AceMusicClient,
    store_clip: StoreClip,
    *,
    poll_interval: float,
    timeout: float,
) -> dict[str, Any]:
    """Make the request's songs at ACE and store them; returns ``{"clip_ids": [...]}``.

    ``store_clip(data, fmt, sha256, clip_id)`` uploads one song and inserts its clip. A task whose clip is already
    stored (a requeued job) is not fetched again.
    """
    params = dict(job.input_params or {})
    versions = int(params.get("ace_versions") or 1)
    request = ace_music.params(params)
    wanted = params.get("format") or "wav"
    deadline = time.monotonic() + timeout

    # Every song ACE accepted is collected before a failure is reported, so a refused submit or a failed song doesn't
    # lose the others ACE made: the caller keeps what was stored and refunds the rest.
    failure: JobProcessingError | None = None
    task_ids = list(job.provider_task_ids or [])
    for n in range(len(task_ids), versions):
        try:
            task_ids.append(await _submit(client, job, n, request, deadline))
        except JobProcessingError as exc:
            failure = exc
            break
        await job.set({Job.provider_task_ids: task_ids})

    clips = {entry["task_id"]: entry["clip_id"] for entry in job.provider_clips or []}
    clip_ids: list[str] = []
    for task_id in task_ids[:versions]:
        if task_id in clips and await Clip.get(PydanticObjectId(clips[task_id])) is not None:
            clip_ids.append(clips[task_id])  # stored before a restart
            continue
        try:
            task = await _poll(client, job, task_id, poll_interval, deadline)
            links = song_links(task)
            url = links.get(wanted) or links.get("mp3")
            if not url:
                raise JobProcessingError("ACE Music finished but returned no song")
            data = await _download(client, url)
        except JobProcessingError as exc:
            failure = failure or exc
            continue
        fmt = audio_format(data, fallback=wanted if links.get(wanted) else "mp3")
        if task_id not in clips:
            clips[task_id] = str(PydanticObjectId())
            await job.set({Job.provider_clips: [{"task_id": t, "clip_id": c} for t, c in clips.items()]})
        clip = await store_clip(data, fmt, hashlib.sha256(data).hexdigest(), PydanticObjectId(clips[task_id]))
        clip_ids.append(str(clip.id))
    if failure is not None:
        raise failure
    return {"clip_ids": clip_ids, "ace_task_ids": task_ids[:versions]}
