"""Voice model service (US-25.1).

Validates reference recordings, charges for training, and records the model.
Transport-agnostic like the other service modules: it raises plain exceptions,
never ``HTTPException``.

The order of validation is the behaviour, not an implementation detail: the
musician is only charged once every check that can reject the request has
already passed, so a bad upload never costs credits.
"""

import asyncio
import hashlib
import io
import logging
import math
from dataclasses import dataclass

from beanie import PydanticObjectId
from beanie.operators import In

from acemusic.storage import StorageBackend, get_storage_backend

from ..models import Clip, Job, NotificationEvent, VoiceModel, VoiceModelStatus
from ..models.common import utcnow
from ..models.voice_model import (
    MAX_REFERENCE_BYTES,
    MAX_REFERENCE_FILES,
    MIN_REFERENCE_FILES,
    MIN_REFERENCE_SECONDS,
    MIN_SAMPLE_RATE_HZ,
)
from . import ace_music, credits as credits_service, screening

logger = logging.getLogger(__name__)


class VoiceModelError(Exception):
    """A reference set that cannot be trained on."""


class VoiceModelNotFoundError(Exception):
    """No such voice model — unknown id, or one belonging to someone else.

    Deliberately one error for both: telling the two apart would confirm that another
    user's model exists.
    """


class VoiceModelNotReadyError(Exception):
    """The voice exists but has no usable weights yet (still training, or failed)."""


@dataclass(frozen=True)
class ReferenceAudio:
    """One uploaded reference and what could be measured from it."""

    filename: str
    data: bytes
    sample_rate: int
    duration: float
    peak: float

    #: Coarse spectral fingerprint, used only for the consistency check below.
    centroid: float


def _probe_sync(filename: str, data: bytes) -> ReferenceAudio:
    """Decode ``data`` far enough to validate it.

    Raises :class:`VoiceModelError` naming the file, because "a file is invalid"
    is useless when ten were uploaded.
    """
    import numpy as np
    import soundfile as sf

    try:
        audio, sample_rate = sf.read(io.BytesIO(data), always_2d=True)
    except Exception as exc:
        # soundfile decodes wav/flac/ogg. An mp3 or a corrupt body lands here.
        raise VoiceModelError(
            f"{filename}: could not be read as audio. Upload WAV or FLAC at {MIN_SAMPLE_RATE_HZ} Hz or above."
        ) from exc

    if audio.size == 0:
        raise VoiceModelError(f"{filename}: contains no audio.")

    mono = audio.mean(axis=1)
    duration = len(mono) / float(sample_rate) if sample_rate else 0.0
    peak = float(np.max(np.abs(mono))) if mono.size else 0.0

    # Spectral centroid as a very coarse timbre fingerprint. See
    # check_consistency for what this is and is not.
    spectrum = np.abs(np.fft.rfft(mono * np.hanning(len(mono)))) if mono.size > 1 else np.zeros(1)
    freqs = np.fft.rfftfreq(len(mono), 1.0 / sample_rate) if mono.size > 1 else np.zeros(1)
    total = float(spectrum.sum())
    centroid = float((spectrum * freqs).sum() / total) if total > 0 else 0.0

    return ReferenceAudio(
        filename=filename,
        data=data,
        sample_rate=int(sample_rate),
        duration=duration,
        peak=peak,
        centroid=centroid if math.isfinite(centroid) else 0.0,
    )


def check_file_count(count: int) -> None:
    """Reject a reference set that is too small or too large, before reading anything."""
    uploaded = f"{count} was uploaded" if count == 1 else f"{count} were uploaded"

    if count < MIN_REFERENCE_FILES:
        raise VoiceModelError(f"Training needs at least {MIN_REFERENCE_FILES} reference files; {uploaded}.")
    if count > MAX_REFERENCE_FILES:
        raise VoiceModelError(f"Training takes at most {MAX_REFERENCE_FILES} reference files; {uploaded}.")


def check_reference(reference: ReferenceAudio) -> None:
    """Reject one reference that cannot usefully be trained on.

    Every message names the file, since the point is to tell the musician which
    recording to replace.
    """
    if reference.sample_rate < MIN_SAMPLE_RATE_HZ:
        raise VoiceModelError(
            f"{reference.filename}: sample rate is {reference.sample_rate} Hz, "
            f"below the {MIN_SAMPLE_RATE_HZ} Hz minimum."
        )

    if reference.duration < MIN_REFERENCE_SECONDS:
        raise VoiceModelError(
            f"{reference.filename}: is {reference.duration:.2f}s long, " f"below the {MIN_REFERENCE_SECONDS}s minimum."
        )

    # Silence trains nothing, and finding that out after ten minutes of GPU time
    # and 10 credits is a bad trade.
    if reference.peak < 0.01:
        raise VoiceModelError(f"{reference.filename}: is silent or almost silent.")


def check_consistency(references: list[ReferenceAudio]) -> None:
    """Reject a reference set whose files clearly are not the same source.

    **This is not speaker verification.** Comparing "similar vocal
    characteristics" properly needs speaker embeddings; this compares spectral
    centroids, which catches the mistake that actually happens — a drum loop or a
    backing track mixed in among the vocal takes — and will not catch two
    different people with similar timbre. The PR and the docs say so rather than
    implying otherwise.

    The threshold is deliberately loose: a false reject costs the musician a
    usable model, which is worse than training on one slightly odd take.
    """
    centroids = [r.centroid for r in references if r.centroid > 0]

    if len(centroids) < 2:
        return

    median = sorted(centroids)[len(centroids) // 2]

    if median <= 0:
        return

    for reference in references:
        if reference.centroid <= 0:
            continue
        # An octave-and-a-half either side of the median. Vocal takes vary; a
        # drum loop does not land anywhere near a voice.
        ratio = reference.centroid / median
        if ratio > 3.0 or ratio < (1 / 3.0):
            raise VoiceModelError(
                f"{reference.filename}: does not sound like the other references "
                f"(very different spectral balance). Remove it, or train it separately."
            )


async def validate_references(files: list[tuple[str, bytes]]) -> list[ReferenceAudio]:
    """Run every check, in the order that keeps a rejection free.

    Raises :class:`VoiceModelError` on the first problem, naming the file.
    """
    check_file_count(len(files))

    for filename, data in files:
        if len(data) > MAX_REFERENCE_BYTES:
            raise VoiceModelError(f"{filename}: exceeds the {MAX_REFERENCE_BYTES} byte limit for one reference.")

    # Decoding is CPU work; keep it off the event loop.
    references = await asyncio.gather(*(asyncio.to_thread(_probe_sync, filename, data) for filename, data in files))

    for reference in references:
        check_reference(reference)

    check_consistency(list(references))
    return list(references)


async def refuse_ace_music_songs(files: list[tuple[str, bytes]]) -> None:
    """Refuse, before the charge, an upload that is an exact copy of a song made with ACE Music, whose songs may not be
    used to train a model. A re-encoded or edited copy isn't recognised; the Terms bind the user for those."""
    hashes = [hashlib.sha256(data).hexdigest() for _, data in files]
    if await Clip.find(In(Clip.content_sha256, hashes)).count():
        raise VoiceModelError(ace_music.VOICE_TRAINING_DETAIL)


async def create_training_job(
    user_id: str,
    name: str,
    files: list[tuple[str, bytes]],
    *,
    description: str | None = None,
    method: str = "lora",
) -> tuple[VoiceModel, Job]:
    """Validate, charge, store, and queue a voice-training run with ``method`` (``lora`` or ``lokr``, #694).

    Nothing is charged or stored until validation passes, and if queueing fails
    after the charge the credits are refunded before the error propagates —
    otherwise a musician pays 10 credits for a job that never existed.
    """
    if not name or not name.strip():
        raise VoiceModelError("Give the voice model a name.")

    references = await validate_references(files)
    await refuse_ace_music_songs(files)
    moderation_flags = await screening.enforce(name, description, saving=True)

    uid = PydanticObjectId(user_id)
    cost = credits_service.get_voice_training_cost(method)

    model = VoiceModel(
        user_id=uid,
        name=name.strip(),
        description=(description or "").strip() or None,
        status=VoiceModelStatus.QUEUED,
        credits_charged=cost,
        moderation_flags=moderation_flags,
    )

    storage = get_storage_backend()

    job = await credits_service.charge_and_create(
        user_id=uid,
        cost=cost,
        action_type="voice_training",
        create=lambda: _store_and_queue(storage, model, references, method),
    )
    return model, job


async def _store_and_queue(
    storage: StorageBackend, model: VoiceModel, references: list[ReferenceAudio], method: str
) -> Job:
    """Persist the model and its references and queue the run — or leave none of it behind."""
    try:
        await model.insert()
        await model.set({"reference_paths": await _store_references(storage, model, references)})

        job = Job(
            user_id=model.user_id,
            # Voice training is account-scoped, not workspace-scoped: the model is
            # usable from every workspace. The field is required, so it carries the
            # model id to keep the record self-describing rather than a fake id.
            workspace_id=model.id,
            job_type="voice_training",
            input_params={
                "voice_model_id": str(model.id),
                "reference_count": len(references),
                "method": method,
            },
        )
        await job.insert()

        await model.set({"job_id": job.id})
    except BaseException:
        # charge_and_create gives the credits back; the half-written model is ours to remove.
        await _cleanup_partial(storage, model)
        raise

    return job


async def _store_references(storage: StorageBackend, model: VoiceModel, references: list[ReferenceAudio]) -> list[str]:
    """Upload the references and return their storage keys, in upload order."""
    paths: list[str] = []

    for index, reference in enumerate(references):
        suffix = reference.filename.rsplit(".", 1)[-1].lower() if "." in reference.filename else "wav"
        path = f"{model.user_id}/voice-models/{model.id}/ref-{index}.{suffix}"
        await asyncio.to_thread(storage.upload, path, reference.data)
        paths.append(path)

    return paths


async def _cleanup_partial(storage: StorageBackend, model: VoiceModel) -> None:
    """Best-effort removal of a half-created model's objects and record."""
    for path in model.reference_paths:
        try:
            await asyncio.to_thread(storage.delete, path)
        except Exception:  # pragma: no cover - cleanup is best-effort
            logger.exception("Failed to delete orphaned voice reference %s", path)

    try:
        if model.id is not None:
            await model.delete()
    except Exception:  # pragma: no cover
        logger.exception("Failed to delete partial voice model %s", model.id)


async def fail_training(model: VoiceModel, reason: str) -> VoiceModel:
    """Mark a model failed and refund what its training cost.

    The refund uses ``credits_charged`` rather than the current price, so a
    change to the cost table cannot alter what someone already paid gets back.
    """
    await model.set({"status": VoiceModelStatus.FAILED, "error": reason})

    if model.credits_charged > 0:
        # refund_credits ledgers the movement itself (US-26.1), so this no longer
        # writes its own row — and no longer re-reads the user for balance_after,
        # which a concurrent charge could have moved between the two statements.
        await credits_service.refund_credits(
            model.user_id,
            model.credits_charged,
            action_type="voice_training_refund",
            job_id=str(model.job_id) if model.job_id else "",
        )

    return model


#: Phases the worker reports, in order. Anything else is treated as unknown rather
#: than silently mapped onto one of these.
TRAINING_PHASES = ("preprocessing", "training", "finalizing")


async def notify_training_finished(model: VoiceModel, *, succeeded: bool) -> NotificationEvent:
    """Record the in-app notification for a finished training run.

    It reaches the user through the in-app inbox (#537). Email is listed as optional
    in the story and there is no mail path here, so none is claimed.
    """
    event = NotificationEvent(
        user_id=model.user_id,
        voice_model_id=model.id,
        event_type="voice_training_complete" if succeeded else "voice_training_failed",
        channel="in_app",
        payload={
            "voice_model_id": str(model.id),
            "name": model.name,
            # The reason matters more than the fact on a failure: "training failed"
            # with no cause is not actionable.
            **({} if succeeded else {"error": model.error or "Training failed"}),
        },
    )
    await event.insert()
    return event


def describe_progress(job: Job | None, model: VoiceModel) -> dict:
    """What the status endpoint reports for a training run.

    The percentage is **derived, not invented**. ACE-Step reports steps and epochs,
    not a fraction, so where no total is knowable this is ``None`` rather than a
    number that looks authoritative and is not — a progress bar that lies is worse
    than one that says "working".
    """
    detail = (job.progress_detail if job else None) or {}
    phase = (job.progress if job else None) or None

    if model.status is VoiceModelStatus.READY:
        return {"phase": "complete", "progress": 100.0, "eta_seconds": 0.0, "status": model.status.value}

    if model.status is VoiceModelStatus.FAILED:
        return {
            "phase": "failed",
            "progress": None,
            "eta_seconds": None,
            "status": model.status.value,
            "error": model.error,
        }

    step = detail.get("step")
    total = detail.get("total_steps")
    progress = None

    if isinstance(step, (int, float)) and isinstance(total, (int, float)) and total > 0:
        progress = round(min(100.0, max(0.0, 100.0 * float(step) / float(total))), 1)

    return {
        "phase": phase if phase in TRAINING_PHASES else (phase or "queued"),
        "progress": progress,
        "eta_seconds": detail.get("eta_seconds"),
        "status": model.status.value,
        "step": step,
        "epoch": detail.get("epoch"),
        "loss": detail.get("loss"),
    }


async def find_model_for_job(job_id: str, user_id: str) -> tuple[VoiceModel, Job] | None:
    """The voice model and job for ``job_id``, only if ``user_id`` owns the model.

    Ownership is resolved through the *model*, so another user's training run is
    indistinguishable from one that does not exist.
    """
    try:
        oid = PydanticObjectId(job_id)
    except Exception:
        return None

    model = await VoiceModel.find_one(VoiceModel.job_id == oid, VoiceModel.user_id == PydanticObjectId(user_id))

    if model is None:
        return None

    job = await Job.get(oid)
    return (model, job) if job is not None else None


async def list_voice_models(user_id: str) -> list[VoiceModel]:
    """Every voice model owned by ``user_id``, newest first."""
    uid = PydanticObjectId(user_id)
    models = await VoiceModel.find(VoiceModel.user_id == uid).to_list()
    models.sort(key=lambda m: m.created_at, reverse=True)
    return models


async def delete_voice_model(model_id: str, user_id: str) -> bool:
    """Remove a voice model and free its stored objects (US-25.3, AC 3).

    Storage first, then the record: a crash between the two leaves a re-deletable
    row rather than orphaned objects, which is the same ordering ``delete_clip``
    uses. Each object is best-effort — one already missing from the backend must
    not make the model undeletable.

    A model that is still training is refused: deleting the row out from under a
    running job strands the worker and the credits it charged.

    @returns False when there is no such model for this user.
    """
    model = await find_owned_model(model_id, user_id)

    if model is None:
        return False

    if model.status in (VoiceModelStatus.QUEUED, VoiceModelStatus.TRAINING):
        raise VoiceModelError("This voice is still training. Wait for it to finish before deleting it.")

    storage = get_storage_backend()

    for key in [*model.reference_paths, *([model.weights_path] if model.weights_path else [])]:
        try:
            await asyncio.to_thread(storage.delete, key)
        except Exception:  # pragma: no cover - cleanup is best-effort
            logger.exception("Could not delete voice model object %s", key)

    await model.delete()
    return True


async def rename_voice_model(
    model_id: str, user_id: str, *, name: str | None = None, description: str | None = None
) -> VoiceModel | None:
    """Update a voice model's name and/or description (US-25.3, AC 2).

    Only these two fields; status and weights are the system's, not the client's.

    "Renaming updates it everywhere it appears" holds because there is **one row** —
    the name is not denormalised. The exception is a notification already sent,
    which keeps the name it was sent with, and that is correct: it describes what
    happened at the time.

    @returns None when there is no such model for this user.
    """
    model = await find_owned_model(model_id, user_id)

    if model is None:
        return None

    if name is not None:
        cleaned = name.strip()
        if not cleaned:
            raise VoiceModelError("Give the voice model a name.")
        model.name = cleaned

    if description is not None:
        model.description = description.strip() or None

    # #539: screen the whole name + description, so text stored before a rule existed is caught too.
    # Only a category the model doesn't carry yet sends it back to the moderation queue.
    flags = await screening.enforce(model.name, model.description, saving=True)
    new_flags = [flag for flag in flags if flag not in model.moderation_flags]
    fields = {"name": model.name, "description": model.description, "updated_at": utcnow()}
    update: dict = {"$set": fields}
    if new_flags:
        update = {
            "$set": {**fields, "moderation_reviewed_at": None},
            "$addToSet": {"moderation_flags": {"$each": new_flags}},
        }
        model.moderation_flags = [*model.moderation_flags, *new_flags]
        model.moderation_reviewed_at = None
    await VoiceModel.find_one(VoiceModel.id == model.id).update(update)
    return model


async def find_owned_model(model_id: str, user_id: str) -> VoiceModel | None:
    """A voice model, only if ``user_id`` owns it.

    Ownership is part of the query rather than a check afterwards, so there is no
    path that reads someone else's model at all.
    """
    try:
        oid = PydanticObjectId(model_id)
    except Exception:
        return None

    return await VoiceModel.find_one(VoiceModel.id == oid, VoiceModel.user_id == PydanticObjectId(user_id))


async def weights_for(model_id: str, user_id: str) -> str:
    """The loadable adapter path of a voice ``user_id`` owns and can generate with (US-25.4).

    Both the request path (before charging) and the worker (before submitting) go
    through this, so "is this voice usable" is decided in one place.
    """
    model = await find_owned_model(model_id, user_id)

    if model is None:
        raise VoiceModelNotFoundError("Voice model not found.")
    if not model.is_usable:
        raise VoiceModelNotReadyError(f"Voice model '{model.name}' is not ready to use yet.")

    # is_usable already asserts weights_path is set; the cast keeps the return type honest.
    return str(model.weights_path)
