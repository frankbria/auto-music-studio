"""Tests for the async job processor (US-9.2).

Pure helper tests run in CI (no services). The lifecycle/claim/shutdown tests are
marked ``integration``: they run against a real local MongoDB (``mongo_db``) and a
real :class:`LocalStorage` backend, with only the external, account-gated ACE-Step
HTTP client replaced by an in-process double (mirrors ``tests/test_generate.py``).
"""

import asyncio
import io
import logging
import os
import threading
import time
import wave

import pytest
from beanie import PydanticObjectId

from acemusic.api.models import Clip, Job, JobStatus
from acemusic.api.tasks.processor import JobProcessor
from acemusic.runpod_client import RunPodError
from acemusic.storage import LocalStorage
from tests.users import make_user

# ---------------------------------------------------------------------------
# In-process ACE-Step double + helpers
# ---------------------------------------------------------------------------


class _ConcurrencyTracker:
    """Records the peak number of overlapping ``query_result`` calls (real threads)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.current = 0
        self.max = 0

    def enter(self) -> None:
        with self._lock:
            self.current += 1
            self.max = max(self.max, self.current)
        # Hold the slot briefly so genuine overlap is observable.
        time.sleep(0.05)

    def exit(self) -> None:
        with self._lock:
            self.current -= 1


class _FakeAceClient:
    """Synchronous ACE-Step stand-in driven by canned results."""

    def __init__(
        self,
        *,
        audio_urls=None,
        audio: bytes = b"FAKE-WAV-BYTES",
        status: str = "completed",
        error: str | None = None,
        pending_forever: bool = False,
        track: _ConcurrencyTracker | None = None,
        fail_download_after: int | None = None,
    ) -> None:
        self._audio_urls = ["http://ace/a.wav", "http://ace/b.wav"] if audio_urls is None else audio_urls
        self._audio = audio
        self._status = status
        self._error = error
        self._pending_forever = pending_forever
        self._track = track
        self._fail_download_after = fail_download_after
        self._downloads = 0
        self.submitted: list[dict] = []
        # The real client carries this; the voice adapter (US-25.4) reads it to know
        # which host's LoRA state a submit belongs to.
        self.base_url = "http://ace-step.test"

    def submit_task(self, **kwargs) -> str:
        self.submitted.append(kwargs)
        return "task-123"

    def query_result(self, task_id: str, timeout: float = 10.0) -> dict:
        if self._track is not None:
            self._track.enter()
        try:
            if self._pending_forever:
                time.sleep(0.02)
                return {"status": "pending", "audio_urls": [], "error": None}
            if self._status == "failed":
                return {"status": "failed", "audio_urls": [], "error": self._error or "boom"}
            return {"status": "completed", "audio_urls": list(self._audio_urls), "error": None}
        finally:
            if self._track is not None:
                self._track.exit()

    def download_audio(self, url: str, timeout: float = 120.0) -> bytes:
        self._downloads += 1
        if self._fail_download_after is not None and self._downloads > self._fail_download_after:
            raise RuntimeError("download boom")
        return self._audio


class _FakeRunPodClient:
    """Synchronous RunPod stand-in mirroring the AceStep consumer interface."""

    def __init__(
        self,
        *,
        audio_urls=None,
        audio: bytes = b"RUNPOD-WAV-BYTES",
        status: str = "completed",
        error: str | None = None,
        pending_forever: bool = False,
        status_error: Exception | None = None,
        cancel_error: Exception | None = None,
        submit_gate: threading.Event | None = None,
        timing: dict | None = None,
    ) -> None:
        self._timing = timing or {}
        self._audio_urls = ["http://runpod/a.wav"] if audio_urls is None else audio_urls
        self._audio = audio
        self._status = status
        self._error = error
        self._pending_forever = pending_forever
        self._status_error = status_error
        self._cancel_error = cancel_error
        self._submit_gate = submit_gate
        self.submitted: list[dict] = []
        self.cancelled: list[str] = []

    def submit_task(self, **kwargs) -> str:
        self.submitted.append(kwargs)
        if self._submit_gate is not None:
            self._submit_gate.wait(5)  # RunPod still answering the submit
        return "runpod-job-1"

    def query_result(self, task_id: str, timeout: float = 10.0) -> dict:
        if self._status_error is not None:
            raise self._status_error
        if self._pending_forever:
            time.sleep(0.01)
            return {"status": "pending", "audio_urls": [], "error": None}
        if self._status == "failed":
            return {"status": "failed", "audio_urls": [], "error": self._error or "remote boom", **self._timing}
        return {"status": "completed", "audio_urls": list(self._audio_urls), "error": None, **self._timing}

    def download_audio(self, url: str, timeout: float = 120.0) -> bytes:
        return self._audio

    def cancel(self, task_id: str, timeout: float = 10.0) -> None:
        self.cancelled.append(task_id)
        if self._cancel_error is not None:
            raise self._cancel_error


class _ExplodingClient:
    """A client whose every call fails — used to prove the *other* backend ran."""

    def submit_task(self, **kwargs) -> str:  # pragma: no cover - must never be called
        raise AssertionError("wrong backend: local ACE-Step client was used for a remote job")


async def _enqueue(
    input_params: dict | None = None, *, job_type: str = "generate", compute_target: str | None = None
) -> Job:
    job = Job(
        user_id=PydanticObjectId(),
        workspace_id=PydanticObjectId(),
        job_type=job_type,
        compute_target=compute_target,
        status=JobStatus.QUEUED,
        input_params=input_params or {"prompt": "a calm piano ballad", "format": "wav"},
    )
    await job.insert()
    return job


async def _wait_until(predicate, *, timeout: float = 5.0, interval: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if await predicate():
            return True
        await asyncio.sleep(interval)
    return False


def _make_processor(
    fake,
    storage,
    *,
    concurrency: int = 2,
    stale_after: float = 0.0,
    handlers=None,
    runpod=None,
    runpod_timeout: float = 5.0,
) -> JobProcessor:
    # stale_after=0.0: any `processing` job is treated as immediately orphaned, so
    # the requeue-on-startup test is deterministic (production uses a real window).
    return JobProcessor(
        concurrency=concurrency,
        poll_interval=0.01,
        poll_timeout=5.0,
        ace_poll_interval=0.01,
        stale_after=stale_after,
        client_factory=lambda: fake,
        runpod_client_factory=(lambda: runpod) if runpod is not None else None,
        runpod_poll_interval=0.01,
        runpod_timeout=runpod_timeout,
        storage_factory=lambda: storage,
        handlers=handlers,
    )


# ---------------------------------------------------------------------------
# Pure helpers (no services) — run in CI
# ---------------------------------------------------------------------------


class TestBuildSubmitKwargs:
    def test_maps_known_fields(self) -> None:
        params = {
            "prompt": "epic orchestral",
            "duration": 90.0,
            "format": "flac",
            "style": "cinematic",
            "bpm": 120,
            "mode": "song",
            "weirdness": 70,
            # An API-only field the client does not accept must be dropped.
            "weirdness_unknown": "ignored",
        }
        kwargs = JobProcessor._build_submit_kwargs(params)
        assert kwargs["prompt"] == "epic orchestral"
        assert kwargs["audio_duration"] == 90.0
        assert kwargs["format"] == "flac"
        assert kwargs["style"] == "cinematic"
        assert kwargs["bpm"] == 120
        assert kwargs["mode"] == "song"
        assert kwargs["weirdness"] == 70
        assert "weirdness_unknown" not in kwargs
        assert "duration" not in kwargs  # renamed to audio_duration

    def test_minimal_params(self) -> None:
        kwargs = JobProcessor._build_submit_kwargs({"prompt": "lofi"})
        assert kwargs == {"prompt": "lofi"}


class TestClipTitle:
    """#734: a generated clip is titled by the user, else from its prompt."""

    def test_given_title_wins(self) -> None:
        assert JobProcessor._clip_title({"prompt": "lofi", "title": "Night Drive"}) == "Night Drive"

    def test_short_prompt_becomes_the_title(self) -> None:
        assert JobProcessor._clip_title({"prompt": "  upbeat   pop anthem "}) == "upbeat pop anthem"

    def test_only_the_first_line_of_a_multiline_prompt_is_used(self) -> None:
        assert JobProcessor._clip_title({"prompt": "upbeat pop\nwith a key change"}) == "upbeat pop"

    def test_section_tags_are_dropped_from_a_lyrics_prompt(self) -> None:
        assert JobProcessor._clip_title({"prompt": "[Verse]\nWe cross the river"}) == "We cross the river"

    def test_long_prompt_is_cut_at_a_word(self) -> None:
        title = JobProcessor._clip_title({"prompt": "cinematic epic orchestral " * 10})
        assert title == "cinematic epic orchestral cinematic epic orchestral…"

    def test_a_tag_only_prompt_falls_back_to_the_style(self) -> None:
        assert JobProcessor._clip_title({"prompt": "[Intro]", "style": "lo-fi, ambient"}) == "lo-fi, ambient"

    def test_a_tag_only_prompt_falls_back_to_the_first_lyric_line(self) -> None:
        params = {"prompt": "[Intro]", "lyrics": "[Intro]\n\n[Verse]\nWe cross the river\nand keep going"}
        assert JobProcessor._clip_title(params) == "We cross the river"

    def test_no_text_anywhere_leaves_it_untitled(self) -> None:
        assert JobProcessor._clip_title({"prompt": "[Intro]", "lyrics": "[Outro]"}) is None


def _wav(seconds: float, rate: int = 8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x00\x00" * int(seconds * rate))
    return buf.getvalue()


class TestMeasuredDuration:
    """#734: a generated clip's duration is the audio's real length."""

    def test_reads_a_wav_length(self) -> None:
        assert JobProcessor._measured_duration(_wav(1.5)) == pytest.approx(1.5)

    def test_unreadable_audio_is_none(self) -> None:
        assert JobProcessor._measured_duration(b"FAKE-WAV-BYTES") is None


# ---------------------------------------------------------------------------
# Lifecycle / claim / shutdown — integration (real MongoDB + LocalStorage)
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestLifecycle:
    async def test_queued_job_runs_to_completed(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        fake = _FakeAceClient(audio_urls=["http://ace/a.wav", "http://ace/b.wav"])
        proc = _make_processor(fake, storage)
        job = await _enqueue()

        await proc.start()
        try:
            done = await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc.stop()

        assert done, "job did not reach completed"
        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.COMPLETED
        assert refreshed.started_at is not None
        assert refreshed.completed_at is not None
        clip_ids = refreshed.result["clip_ids"]
        assert len(clip_ids) == 2

        clips = await Clip.find(Clip.user_id == job.user_id).to_list()
        assert len(clips) == 2
        for clip in clips:
            assert storage.download(clip.file_path) == b"FAKE-WAV-BYTES"
            assert clip.workspace_id == job.workspace_id

    async def test_clip_metadata_persisted_from_params(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        fake = _FakeAceClient(audio_urls=["http://ace/only.wav"])
        proc = _make_processor(fake, storage, concurrency=1)
        job = await _enqueue(
            {
                "prompt": "house loop",
                "format": "wav",
                "style": "deep house",
                "bpm": 124,
                "key": "A minor",
                "model": "turbo",
                "seed": 7,
                "mode": "sound",
            }
        )

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc.stop()

        clip = (await Clip.find(Clip.user_id == job.user_id).to_list())[0]
        assert clip.format == "wav"
        assert clip.style_tags == ["deep house"]
        assert clip.bpm == 124
        assert clip.key == "A minor"
        assert clip.model == "turbo"
        assert clip.seed == 7
        assert clip.generation_mode == "sound"

    async def test_every_take_gets_the_title(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        fake = _FakeAceClient(audio_urls=["http://ace/a.wav", "http://ace/b.wav"])
        proc = _make_processor(fake, storage, concurrency=1)
        job = await _enqueue({"prompt": "lofi", "format": "wav", "title": "Night Drive"})

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc.stop()

        clips = await Clip.find(Clip.user_id == job.user_id).to_list()
        assert [c.title for c in clips] == ["Night Drive", "Night Drive"]

    async def test_clip_duration_is_measured_from_the_audio(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        fake = _FakeAceClient(audio_urls=["http://ace/only.wav"], audio=_wav(1.5))
        proc = _make_processor(fake, storage, concurrency=1)
        job = await _enqueue({"prompt": "lofi", "format": "wav", "duration": 90.0})

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc.stop()

        clip = (await Clip.find(Clip.user_id == job.user_id).to_list())[0]
        assert clip.duration == pytest.approx(1.5)

    async def test_unmeasurable_audio_keeps_the_requested_duration(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        fake = _FakeAceClient(audio_urls=["http://ace/only.wav"])
        proc = _make_processor(fake, storage, concurrency=1)
        job = await _enqueue({"prompt": "lofi", "format": "wav", "duration": 90.0})

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc.stop()

        clip = (await Clip.find(Clip.user_id == job.user_id).to_list())[0]
        assert clip.duration == 90.0

    async def test_untitled_job_is_titled_from_its_prompt(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        fake = _FakeAceClient(audio_urls=["http://ace/only.wav"])
        proc = _make_processor(fake, storage, concurrency=1)
        job = await _enqueue({"prompt": "a calm piano ballad", "format": "wav"})

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc.stop()

        clip = (await Clip.find(Clip.user_id == job.user_id).to_list())[0]
        assert clip.title == "a calm piano ballad"

    async def test_bpm_auto_is_not_persisted_as_int(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        fake = _FakeAceClient(audio_urls=["http://ace/only.wav"])
        proc = _make_processor(fake, storage, concurrency=1)
        job = await _enqueue({"prompt": "x", "format": "wav", "bpm": "auto"})

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc.stop()

        clip = (await Clip.find(Clip.user_id == job.user_id).to_list())[0]
        assert clip.bpm is None

    async def test_failed_generation_records_error(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        fake = _FakeAceClient(status="failed", error="model overloaded")
        proc = _make_processor(fake, storage)
        job = await _enqueue()

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED))
        finally:
            await proc.stop()

        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.FAILED
        assert refreshed.error_detail == "model overloaded"
        assert refreshed.error.startswith("This track didn't finish. Any credits it used were refunded.")
        assert await Clip.find(Clip.user_id == job.user_id).to_list() == []

    async def test_completed_without_audio_marks_failed(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        fake = _FakeAceClient(audio_urls=[])  # completed but empty
        proc = _make_processor(fake, storage)
        job = await _enqueue()

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED))
        finally:
            await proc.stop()

        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.FAILED
        assert "no audio" in (refreshed.error_detail or "").lower()

    async def test_partial_failure_rolls_back_stored_clips(self, mongo_db, tmp_path) -> None:
        # Second download fails after the first clip is already stored — the job
        # fails and the first clip's record AND file must be rolled back.
        storage = LocalStorage(root_dir=tmp_path)
        fake = _FakeAceClient(audio_urls=["http://ace/a.wav", "http://ace/b.wav"], fail_download_after=1)
        proc = _make_processor(fake, storage)
        job = await _enqueue()

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED))
        finally:
            await proc.stop()

        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.FAILED
        assert await Clip.count() == 0, "orphaned clip record not rolled back"
        leftover = [f for _root, _dirs, files in os.walk(tmp_path) for f in files]
        assert leftover == [], "orphaned storage file not rolled back"

    async def test_two_concurrent_jobs_complete_without_corruption(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        tracker = _ConcurrencyTracker()
        fake = _FakeAceClient(audio_urls=["http://ace/a.wav", "http://ace/b.wav"], track=tracker)
        proc = _make_processor(fake, storage, concurrency=2)
        job_a = await _enqueue({"prompt": "first", "format": "wav"})
        job_b = await _enqueue({"prompt": "second", "format": "wav"})

        await proc.start()
        try:
            done = await _wait_until(
                lambda: _all_status([job_a.id, job_b.id], JobStatus.COMPLETED),
                timeout=8.0,
            )
        finally:
            await proc.stop()

        assert done, "both jobs did not complete"
        assert tracker.max >= 2, "jobs did not actually run concurrently"

        refreshed_a = await Job.get(job_a.id)
        refreshed_b = await Job.get(job_b.id)
        ids_a = set(refreshed_a.result["clip_ids"])
        ids_b = set(refreshed_b.result["clip_ids"])
        assert len(ids_a) == 2 and len(ids_b) == 2
        assert ids_a.isdisjoint(ids_b), "clip ids leaked between jobs"
        assert await Clip.count() == 4


@pytest.mark.integration
class TestRemoteRunPod:
    """Generation jobs routed to remote (RunPod) compute (US-11.2)."""

    async def test_remote_job_runs_via_runpod_and_stores_clips(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        remote = _FakeRunPodClient(audio_urls=["http://runpod/a.wav", "http://runpod/b.wav"])
        proc = _make_processor(_ExplodingClient(), storage, runpod=remote)
        job = await _enqueue(compute_target="remote")

        await proc.start()
        try:
            done = await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc.stop()

        assert done, "remote job did not reach completed"
        # The remote client ran (the local _ExplodingClient would have failed the job).
        assert remote.submitted, "RunPod client was not used for the remote job"
        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.COMPLETED
        assert len(refreshed.result["clip_ids"]) == 2
        assert "runpod" not in refreshed.result  # RunPod sent no timings, so none are stored
        clips = await Clip.find(Clip.user_id == job.user_id).to_list()
        assert len(clips) == 2
        for clip in clips:
            assert storage.download(clip.file_path) == b"RUNPOD-WAV-BYTES"

    async def test_remote_timings_are_stored_and_logged(self, mongo_db, tmp_path, caplog) -> None:
        remote = _FakeRunPodClient(timing={"delay_ms": 41000, "execution_ms": 23500})
        proc = _make_processor(_ExplodingClient(), LocalStorage(root_dir=tmp_path), runpod=remote)
        job = await _enqueue(compute_target="remote")

        with caplog.at_level(logging.INFO, logger="acemusic.api.tasks.processor"):
            await proc.start()
            try:
                assert await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
            finally:
                await proc.stop()

        refreshed = await Job.get(job.id)
        assert refreshed.result["runpod"] == {"delay_ms": 41000, "execution_ms": 23500}
        [line] = [r for r in caplog.records if r.getMessage().startswith("RunPod job runpod-job-1")]
        assert line.fields == {
            "runpod_job": "runpod-job-1",
            "job_id": str(job.id),
            "delay_ms": 41000,
            "execution_ms": 23500,
        }

    async def test_a_failed_remote_job_still_logs_its_timings(self, mongo_db, tmp_path, caplog) -> None:
        # A failed run used GPU time too, so its cost is counted.
        remote = _FakeRunPodClient(status="failed", error="worker OOM", timing={"delay_ms": 5000, "execution_ms": 900})
        proc = _make_processor(_ExplodingClient(), LocalStorage(root_dir=tmp_path), runpod=remote)
        job = await _enqueue(compute_target="remote")

        with caplog.at_level(logging.INFO, logger="acemusic.api.tasks.processor"):
            await proc.start()
            try:
                assert await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED))
            finally:
                await proc.stop()

        [line] = [r for r in caplog.records if r.getMessage().startswith("RunPod job runpod-job-1")]
        assert "failed" in line.getMessage() and line.fields["execution_ms"] == 900

    async def test_remote_failure_surfaces_error(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        remote = _FakeRunPodClient(status="failed", error="GPU OOM on worker")
        proc = _make_processor(_ExplodingClient(), storage, runpod=remote)
        job = await _enqueue(compute_target="remote")

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED))
        finally:
            await proc.stop()

        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.FAILED
        assert refreshed.error_detail == "GPU OOM on worker"
        assert "GPU" not in refreshed.error, "an operator's text never reaches the musician (#339)"

    async def test_remote_timeout_surfaces_error(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        remote = _FakeRunPodClient(pending_forever=True)
        # Tiny runpod_timeout so the poll budget is exhausted quickly.
        proc = _make_processor(_ExplodingClient(), storage, runpod=remote, runpod_timeout=0.05)
        job = await _enqueue(compute_target="remote")

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED))
        finally:
            await proc.stop()

        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.FAILED
        assert "timed out" in (refreshed.error_detail or "").lower()
        # A job the API gave up on must not stay queued at RunPod, where it could start later, unwatched.
        assert remote.cancelled == ["runpod-job-1"]

    async def test_shutdown_during_the_submit_still_cancels_the_accepted_job(self, mongo_db, tmp_path) -> None:
        gate = threading.Event()
        remote = _FakeRunPodClient(pending_forever=True, submit_gate=gate)
        proc = _make_processor(_ExplodingClient(), LocalStorage(root_dir=tmp_path), runpod=remote)
        await _enqueue(compute_target="remote")

        await proc.start()

        async def submitting() -> bool:
            return bool(remote.submitted)

        assert await _wait_until(submitting)
        stopping = asyncio.create_task(proc.stop())  # shutdown while RunPod is still accepting the job
        await asyncio.sleep(0.05)
        gate.set()  # ...and RunPod accepts it
        await stopping

        assert remote.cancelled == ["runpod-job-1"]

    async def test_a_status_error_cancels_the_remote_job(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        remote = _FakeRunPodClient(status_error=RunPodError("RunPod status failed: 404 not found"))
        proc = _make_processor(_ExplodingClient(), storage, runpod=remote)
        job = await _enqueue(compute_target="remote")

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED))
        finally:
            await proc.stop()

        assert (await Job.get(job.id)).status == JobStatus.FAILED
        assert remote.cancelled == ["runpod-job-1"]

    async def test_a_failed_cancel_still_fails_the_job_with_its_own_reason(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        remote = _FakeRunPodClient(pending_forever=True, cancel_error=RunPodError("RunPod cancel failed: 500"))
        proc = _make_processor(_ExplodingClient(), storage, runpod=remote, runpod_timeout=0.05)
        job = await _enqueue(compute_target="remote")

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED))
        finally:
            await proc.stop()

        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.FAILED
        assert "timed out" in (refreshed.error_detail or "").lower()
        assert remote.cancelled == ["runpod-job-1"]

    async def test_a_finished_remote_job_is_not_cancelled(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        done = _FakeRunPodClient()
        failed = _FakeRunPodClient(status="failed", error="GPU OOM on worker")
        for remote, status in ((done, JobStatus.COMPLETED), (failed, JobStatus.FAILED)):
            proc = _make_processor(_ExplodingClient(), storage, runpod=remote)
            job = await _enqueue(compute_target="remote")
            await proc.start()
            try:
                assert await _wait_until(lambda: _is_status(job.id, status))
            finally:
                await proc.stop()
            assert remote.cancelled == []

    async def test_remote_job_without_factory_fails_clearly(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        # runpod=None → no factory, but a job is still routed remote.
        proc = _make_processor(_ExplodingClient(), storage, runpod=None)
        job = await _enqueue(compute_target="remote")

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED))
        finally:
            await proc.stop()

        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.FAILED
        assert "runpod is not configured" in (refreshed.error_detail or "").lower()
        assert "RUNPOD" not in refreshed.error.upper()

    async def test_local_job_still_uses_ace_step(self, mongo_db, tmp_path) -> None:
        # A job with compute_target="local" must ignore the configured RunPod client.
        storage = LocalStorage(root_dir=tmp_path)
        local = _FakeAceClient(audio_urls=["http://ace/a.wav"])
        remote = _FakeRunPodClient()
        proc = _make_processor(local, storage, runpod=remote)
        job = await _enqueue(compute_target="local")

        await proc.start()
        try:
            await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc.stop()

        assert local.submitted, "local ACE-Step client was not used for the local job"
        assert remote.submitted == [], "RunPod client must not run a local job"


@pytest.mark.integration
class TestClaim:
    async def test_claim_returns_none_when_empty(self, mongo_db, tmp_path) -> None:
        proc = _make_processor(_FakeAceClient(), LocalStorage(root_dir=tmp_path))
        assert await proc._claim_next_job() is None

    async def test_an_enterprise_job_is_claimed_before_older_ones(self, mongo_db, tmp_path) -> None:
        """#695: Enterprise accounts get a priority queue; the priority is set from the owner's tier on insert."""
        proc = _make_processor(_FakeAceClient(), LocalStorage(root_dir=tmp_path))
        free_owner = await make_user("queue-free@example.com")
        enterprise_owner = await make_user("queue-enterprise@example.com", tier="enterprise")
        older = Job(
            user_id=free_owner.id, workspace_id=PydanticObjectId(), job_type="generate", input_params={"prompt": "a"}
        )
        await older.insert()
        newer = Job(
            user_id=enterprise_owner.id,
            workspace_id=PydanticObjectId(),
            job_type="generate",
            input_params={"prompt": "b"},
        )
        await newer.insert()
        assert (older.priority, newer.priority) == (0, 1)

        claimed = await proc._claim_next_job()

        assert str(claimed.id) == str(newer.id)

    async def test_claim_is_exclusive(self, mongo_db, tmp_path) -> None:
        proc = _make_processor(_FakeAceClient(), LocalStorage(root_dir=tmp_path))
        job = await _enqueue()

        # Two workers race for the same single queued job; the atomic
        # find_one_and_update must hand it to exactly one of them.
        first, second = await asyncio.gather(proc._claim_next_job(), proc._claim_next_job())

        claimed = [r for r in (first, second) if r is not None]
        assert len(claimed) == 1, "the same job was claimed by two workers"
        assert str(claimed[0].id) == str(job.id)
        assert claimed[0].status == JobStatus.PROCESSING


@pytest.mark.integration
class TestShutdownAndRequeue:
    async def test_stop_cancels_in_flight_then_restart_requeues(self, mongo_db, tmp_path) -> None:
        storage = LocalStorage(root_dir=tmp_path)
        # A job that never finishes: it sits in `processing` until the worker stops.
        stuck = _FakeAceClient(pending_forever=True)
        proc = _make_processor(stuck, storage, concurrency=1)
        job = await _enqueue()

        await proc.start()
        claimed = await _wait_until(lambda: _is_status(job.id, JobStatus.PROCESSING))
        await proc.stop()
        assert claimed, "job was never claimed"

        # Shutdown left it processing (not failed): it is re-runnable.
        mid = await Job.get(job.id)
        assert mid.status == JobStatus.PROCESSING

        # A fresh processor re-queues the stale job on startup and finishes it.
        good = _FakeAceClient(audio_urls=["http://ace/a.wav"])
        proc2 = _make_processor(good, storage, concurrency=1)
        await proc2.start()
        try:
            done = await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc2.stop()

        assert done, "stale job was not re-queued and completed"
        final = await Job.get(job.id)
        assert final.status == JobStatus.COMPLETED
        assert len(final.result["clip_ids"]) == 1

    async def test_recently_started_job_is_not_requeued(self, mongo_db, tmp_path) -> None:
        # A job a live sibling process started moments ago must survive the startup
        # sweep — only jobs older than stale_after are reclaimed (multi-worker safety).
        from acemusic.api.models.common import utcnow

        proc = _make_processor(_FakeAceClient(), LocalStorage(root_dir=tmp_path), stale_after=3600.0)
        job = Job(
            user_id=PydanticObjectId(),
            workspace_id=PydanticObjectId(),
            job_type="generate",
            status=JobStatus.PROCESSING,
            started_at=utcnow(),
            input_params={"prompt": "x"},
        )
        await job.insert()

        await proc._requeue_stale_jobs()

        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.PROCESSING

    async def test_stale_processing_job_is_requeued(self, mongo_db, tmp_path) -> None:
        from datetime import timedelta

        from acemusic.api.models.common import utcnow

        proc = _make_processor(_FakeAceClient(), LocalStorage(root_dir=tmp_path), stale_after=60.0)
        job = Job(
            user_id=PydanticObjectId(),
            workspace_id=PydanticObjectId(),
            job_type="generate",
            status=JobStatus.PROCESSING,
            started_at=utcnow() - timedelta(seconds=120),
            input_params={"prompt": "x"},
        )
        await job.insert()

        await proc._requeue_stale_jobs()

        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.QUEUED
        assert refreshed.started_at is None


# ---------------------------------------------------------------------------
# Handler registry — dispatch by job_type (US-10.1, Step 2)
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestHandlerRegistry:
    async def test_custom_handler_processes_its_job_type(self, mongo_db, tmp_path) -> None:
        seen: list[str] = []

        async def echo_handler(job: Job) -> dict:
            seen.append(job.job_type)
            return {"echo": job.input_params["value"]}

        proc = _make_processor(
            _FakeAceClient(),
            LocalStorage(root_dir=tmp_path),
            handlers={"echo": echo_handler},
        )
        job = await _enqueue({"value": 42}, job_type="echo")

        await proc.start()
        try:
            done = await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc.stop()

        assert done, "custom-typed job did not complete"
        refreshed = await Job.get(job.id)
        assert refreshed.result == {"echo": 42}
        assert seen == ["echo"]

    async def test_generate_jobs_still_route_to_generate_handler(self, mongo_db, tmp_path) -> None:
        # The registry must not change generate behaviour: a generate job and a
        # custom-typed job each reach their own handler.
        async def noop_handler(job: Job) -> dict:
            return {"handled": True}

        storage = LocalStorage(root_dir=tmp_path)
        fake = _FakeAceClient(audio_urls=["http://ace/a.wav"])
        proc = _make_processor(fake, storage, handlers={"noop": noop_handler})
        gen_job = await _enqueue()
        noop_job = await _enqueue({"x": 1}, job_type="noop")

        await proc.start()
        try:
            done = await _wait_until(lambda: _all_status([gen_job.id, noop_job.id], JobStatus.COMPLETED))
        finally:
            await proc.stop()

        assert done, "jobs did not complete"
        refreshed_gen = await Job.get(gen_job.id)
        assert refreshed_gen.result["clip_ids"], "generate handler did not produce clips"
        refreshed_noop = await Job.get(noop_job.id)
        assert refreshed_noop.result == {"handled": True}

    async def test_unregistered_job_type_is_never_claimed(self, mongo_db, tmp_path) -> None:
        proc = _make_processor(_FakeAceClient(), LocalStorage(root_dir=tmp_path))
        job = await _enqueue({"x": 1}, job_type="mystery")

        await proc.start()
        try:
            claimed = await _wait_until(lambda: _is_status(job.id, JobStatus.PROCESSING), timeout=0.3)
        finally:
            await proc.stop()

        assert not claimed, "a job with no registered handler was claimed"
        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.QUEUED

    async def test_handler_exception_marks_job_failed(self, mongo_db, tmp_path) -> None:
        async def boom_handler(job: Job) -> dict:
            raise RuntimeError("edit boom")

        proc = _make_processor(
            _FakeAceClient(),
            LocalStorage(root_dir=tmp_path),
            handlers={"boom": boom_handler},
        )
        job = await _enqueue({"x": 1}, job_type="boom")

        await proc.start()
        try:
            done = await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED))
        finally:
            await proc.stop()

        assert done, "failing handler did not mark the job failed"
        refreshed = await Job.get(job.id)
        assert refreshed.error_detail == "edit boom"
        assert refreshed.error == (
            "This didn't finish. Any credits it used were refunded. Try again in a few minutes. "
            "If it keeps happening, contact support."
        )

    async def test_stale_requeue_covers_all_registered_types(self, mongo_db, tmp_path) -> None:
        from acemusic.api.models.common import utcnow

        async def noop_handler(job: Job) -> dict:  # pragma: no cover - never runs
            return {}

        proc = _make_processor(
            _FakeAceClient(),
            LocalStorage(root_dir=tmp_path),
            stale_after=0.0,
            handlers={"noop": noop_handler},
        )
        stale = Job(
            user_id=PydanticObjectId(),
            workspace_id=PydanticObjectId(),
            job_type="noop",
            status=JobStatus.PROCESSING,
            started_at=utcnow(),
            input_params={"x": 1},
        )
        await stale.insert()
        unknown = Job(
            user_id=PydanticObjectId(),
            workspace_id=PydanticObjectId(),
            job_type="mystery",
            status=JobStatus.PROCESSING,
            started_at=utcnow(),
            input_params={"x": 1},
        )
        await unknown.insert()

        await proc._requeue_stale_jobs()

        assert (await Job.get(stale.id)).status == JobStatus.QUEUED
        # A type this processor cannot run is left alone for whoever owns it.
        assert (await Job.get(unknown.id)).status == JobStatus.PROCESSING


# ---------------------------------------------------------------------------
# Heartbeat — a live job is never stale, however long its handler runs (#427)
# ---------------------------------------------------------------------------


@pytest.mark.integration
class TestHeartbeat:
    async def _video_job(self, *, started_ago_s: float, heartbeat_ago_s: float | None) -> Job:
        from datetime import timedelta

        from acemusic.api.models.common import utcnow

        job = Job(
            user_id=PydanticObjectId(),
            workspace_id=PydanticObjectId(),
            job_type="video",
            status=JobStatus.PROCESSING,
            started_at=utcnow() - timedelta(seconds=started_ago_s),
            heartbeat_at=None if heartbeat_ago_s is None else utcnow() - timedelta(seconds=heartbeat_ago_s),
            input_params={"clip_id": "x"},
        )
        await job.insert()
        return job

    async def test_video_job_with_live_heartbeat_is_not_requeued(self, mongo_db, tmp_path) -> None:
        # The render has run far longer than the stale window (a slow provider plus
        # the watermark pass), but the sibling working it is still heartbeating.
        proc = _make_processor(_FakeAceClient(), LocalStorage(root_dir=tmp_path), stale_after=60.0)
        job = await self._video_job(started_ago_s=7200, heartbeat_ago_s=1)

        await proc._requeue_stale_jobs()

        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.PROCESSING
        assert refreshed.heartbeat_at is not None

    async def test_video_job_with_dead_heartbeat_is_requeued(self, mongo_db, tmp_path) -> None:
        proc = _make_processor(_FakeAceClient(), LocalStorage(root_dir=tmp_path), stale_after=60.0)
        job = await self._video_job(started_ago_s=7200, heartbeat_ago_s=120)

        await proc._requeue_stale_jobs()

        refreshed = await Job.get(job.id)
        assert refreshed.status == JobStatus.QUEUED
        assert refreshed.started_at is None and refreshed.heartbeat_at is None

    def _sweeping_processor(self, tmp_path) -> JobProcessor:
        # concurrency=0: the worker never claims, so a re-queued job stays visible as queued.
        return JobProcessor(
            concurrency=0,
            poll_interval=0.01,
            stale_after=60.0,
            sweep_interval=0.05,
            client_factory=lambda: _FakeAceClient(),
            storage_factory=lambda: LocalStorage(root_dir=tmp_path),
        )

    async def test_a_job_orphaned_while_running_is_requeued_without_a_restart(self, mongo_db, tmp_path) -> None:
        proc = self._sweeping_processor(tmp_path)
        await proc.start()
        try:
            # Orphaned after start, so only a periodic sweep can find it (#502).
            job = await self._video_job(started_ago_s=7200, heartbeat_ago_s=120)

            async def requeued_yet() -> bool:
                return (await Job.get(job.id)).status == JobStatus.QUEUED

            requeued = await _wait_until(requeued_yet, timeout=2.0)
        finally:
            await proc.stop()
        assert requeued, "the periodic sweep never re-queued the orphaned job"

    async def test_a_failed_sweep_does_not_stop_the_next_one(self, mongo_db, tmp_path, monkeypatch) -> None:
        proc = self._sweeping_processor(tmp_path)
        await proc.start()
        real_sweep, failures = proc._requeue_stale_jobs, []

        async def flaky_sweep() -> None:
            if not failures:
                failures.append(True)
                raise RuntimeError("Mongo went away")
            await real_sweep()

        monkeypatch.setattr(proc, "_requeue_stale_jobs", flaky_sweep)
        try:
            job = await self._video_job(started_ago_s=7200, heartbeat_ago_s=120)

            async def requeued_yet() -> bool:
                return (await Job.get(job.id)).status == JobStatus.QUEUED

            requeued = await _wait_until(requeued_yet, timeout=2.0)
        finally:
            await proc.stop()
        assert failures and requeued

    async def test_a_job_with_a_live_heartbeat_survives_periodic_sweeps(self, mongo_db, tmp_path) -> None:
        proc = self._sweeping_processor(tmp_path)
        await proc.start()
        try:
            job = await self._video_job(started_ago_s=7200, heartbeat_ago_s=1)
            await asyncio.sleep(0.3)  # several sweep intervals
        finally:
            await proc.stop()
        assert (await Job.get(job.id)).status == JobStatus.PROCESSING

    async def test_heartbeat_advances_while_handler_runs(self, mongo_db, tmp_path) -> None:
        release = asyncio.Event()

        async def slow(job: Job) -> dict:
            await release.wait()
            return {"ok": True}

        proc = JobProcessor(
            poll_interval=0.01,
            heartbeat_interval=0.02,
            client_factory=lambda: _FakeAceClient(),
            storage_factory=lambda: LocalStorage(root_dir=tmp_path),
            handlers={"slow": slow},
        )
        job = await _enqueue({"x": 1}, job_type="slow")
        await proc.start()
        try:
            assert await _wait_until(lambda: _is_status(job.id, JobStatus.PROCESSING))
            first = (await Job.get(job.id)).heartbeat_at
            assert first is not None, "claim did not stamp a heartbeat"

            async def _advanced() -> bool:
                return (await Job.get(job.id)).heartbeat_at > first

            assert await _wait_until(_advanced), "heartbeat never advanced during the handler"
            release.set()
            assert await _wait_until(lambda: _is_status(job.id, JobStatus.COMPLETED))
        finally:
            await proc.stop()


# ---------------------------------------------------------------------------
# Status predicates (used by _wait_until)
# ---------------------------------------------------------------------------


async def _is_status(job_id, expected: JobStatus) -> bool:
    job = await Job.get(job_id)
    return job is not None and job.status == expected


async def _all_status(job_ids, expected: JobStatus) -> bool:
    for job_id in job_ids:
        if not await _is_status(job_id, expected):
            return False
    return True
