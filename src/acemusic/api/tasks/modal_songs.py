"""Running a song on Modal (``compute_target="modal"``): spawn, poll, store the audio it returns.

* **Spawning:** Modal's call id is saved on the job (``Job.modal_call_id``) as soon as Modal accepts the song, so a job
  requeued after a restart goes on reading that call and never starts a second one. The function has no retries. A
  shutdown during the spawn can't stop the request in flight, so it is let finish (briefly) and its id saved all the
  same; if the id can't be saved, the call is cancelled rather than left running unwatched.
* **Refused at the spawn** (a budget or quota limit, a bad token, the app not deployed, Modal unreachable): the job
  fails at once as "temporarily unavailable" and is refunded, with no retry. It is logged at error level, which alerts,
  naming only the kind of refusal; a budget refusal says so.
* **Polling:** every ``poll_interval`` seconds until ``timeout`` from the start of this run. Given up on, or failed,
  the call is cancelled so it stops using Modal's budget. A shutdown leaves it running: the requeued job reads it.
* **Storing:** Modal returns the audio itself (it has no storage credentials). Each clip is stored with our others.
  Each output's clip id is saved on the job (``Job.provider_clips``, keyed ``<call id>#<n>``) before any is stored, so
  a job requeued after a crash reuses a clip that is there, and stores a missing one under the same id, never twice.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

from beanie import PydanticObjectId

from acemusic.modal_client import ModalClient, ModalError, ModalRefusedError

from ..models import Clip, Job
from .common import ComputeRefusedError, JobProcessingError

logger = logging.getLogger(__name__)

#: The formats a clip may be stored as; anything else from Modal is stored as the format the job asked for.
_FORMATS = ("wav", "mp3", "flac")

StoreClip = Callable[[bytes, str, PydanticObjectId], Awaitable[Clip]]


#: How long a shutdown waits for a spawn already in flight, to save the call Modal accepts.
_SPAWN_GRACE_SECONDS = 15.0


async def _keep_spawned(client: ModalClient, job: Job, spawn: asyncio.Future) -> None:
    """On shutdown during a spawn: wait (briefly) for Modal's answer and save the call id for the requeued job."""
    try:
        call_id = await asyncio.wait_for(spawn, _SPAWN_GRACE_SECONDS)
    except asyncio.TimeoutError:
        logger.error("Modal spawn still unanswered at shutdown (job %s): a call it accepts will run unwatched", job.id)
        return
    except Exception:
        return  # refused or failed: there is no call to keep
    try:
        await job.set({Job.modal_call_id: call_id})
    except Exception:
        logger.exception("Could not save Modal call %s at shutdown (job %s): cancelling it", call_id, job.id)
        await asyncio.to_thread(client.cancel, call_id)


async def _spawn(client: ModalClient, job: Job, submit_kwargs: dict[str, Any]) -> str:
    spawn = asyncio.ensure_future(asyncio.to_thread(client.submit_song, str(job.id), **submit_kwargs))
    try:
        call_id = await asyncio.shield(spawn)
    except asyncio.CancelledError:
        await _keep_spawned(client, job, spawn)
        raise
    except ModalRefusedError as exc:
        if exc.budget:
            logger.error("Modal refused a song for its budget or quota (job %s): failed and refunded, no retry", job.id)
        else:
            logger.error("Modal refused a song (job %s, %s): failed and refunded, no retry", job.id, exc)
        raise ComputeRefusedError() from None
    await job.set({Job.modal_call_id: call_id})
    return call_id


async def _wait(client: ModalClient, job: Job, call_id: str, poll_interval: float, timeout: float) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while True:
        try:
            out = await asyncio.to_thread(client.result, call_id)
        except ModalError as exc:
            logger.error("Modal song failed (job %s, call %s): %s", job.id, call_id, exc)
            raise ComputeRefusedError() from None
        if out is not None:
            return out
        if time.monotonic() >= deadline:
            raise JobProcessingError(f"Modal song still running after {timeout:.0f}s")
        await asyncio.sleep(poll_interval)


def _clips(out: dict[str, Any], wanted: str) -> list[tuple[bytes, str]]:
    if out.get("status") != "completed":
        raise JobProcessingError(str(out.get("error") or "Modal generation failed")[:300])
    clips = []
    for clip in out.get("clips") or []:
        data = clip.get("bytes") if isinstance(clip, dict) else None
        if isinstance(data, (bytes, bytearray)) and data:
            fmt = clip.get("format")
            clips.append((bytes(data), fmt if fmt in _FORMATS else wanted))
    if not clips:
        raise JobProcessingError("Modal completed but returned no audio")
    return clips


async def run_modal_job(
    job: Job,
    client: ModalClient,
    submit_kwargs: dict[str, Any],
    store_clip: StoreClip,
    *,
    poll_interval: float,
    timeout: float,
) -> list[str]:
    """Make the job's song on Modal and store its clips; returns their ids.

    ``store_clip(data, fmt, clip_id)`` uploads one clip and inserts it under that id; the caller rolls back what was
    stored if a later clip fails.
    """
    call_id = job.modal_call_id or await _spawn(client, job, submit_kwargs)
    try:
        out = await _wait(client, job, call_id, poll_interval, timeout)
    except asyncio.CancelledError:
        raise  # a shutdown: the call goes on, and the requeued job reads it by its saved id
    except BaseException:
        await asyncio.to_thread(client.cancel, call_id)
        raise
    wanted = (job.input_params or {}).get("format") or "wav"
    outputs = _clips(out, wanted)
    keys = [f"{call_id}#{n}" for n in range(len(outputs))]
    clips = {entry["task_id"]: entry["clip_id"] for entry in job.provider_clips or []}
    if any(key not in clips for key in keys):
        clips.update({key: str(PydanticObjectId()) for key in keys if key not in clips})
        await job.set({Job.provider_clips: [{"task_id": key, "clip_id": clip} for key, clip in clips.items()]})
    clip_ids = []
    for key, (data, fmt) in zip(keys, outputs):
        clip_id = PydanticObjectId(clips[key])
        if await Clip.get(clip_id) is None:
            await store_clip(data, fmt, clip_id)
        clip_ids.append(str(clip_id))
    return clip_ids
