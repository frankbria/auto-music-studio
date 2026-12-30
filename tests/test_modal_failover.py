"""The automatic failover: a song RunPod can't take moves to Modal instead of failing.

RunPod and Modal are fakes. RunPod's queue watch runs on a simulated clock (each status read moves it on by
``_STEP`` seconds), so the real numbers are tested: a worker booting for 5 minutes never moves a song, and 180 s with
only throttled workers does. The tests marked ``integration`` use the local MongoDB.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace

import pytest

from acemusic.api.models import Clip, Job, JobStatus, User, Workspace
from acemusic.api.services import credits as credits_service, modal_songs
from acemusic.api.tasks import processor as processor_module
from acemusic.api.tasks.common import COMPUTE_UNAVAILABLE_MESSAGE
from acemusic.api.tasks.processor import JobProcessor
from acemusic.modal_client import ModalRefusedError
from acemusic.runpod_client import RunPodClient, RunPodError
from tests.users import make_user

WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40
_STEP = 5.0  # simulated seconds per RunPod status read: the real poll interval


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class _FakeRunPod:
    """RunPod's answers, normalised as RunPodClient gives them. ``workers`` is what /health counts as live."""

    def __init__(self, clock, *, live, queued_for, then="completed", refuse=None, at_handoff=None, after_cancel=None):
        self.clock = clock
        self.live = live
        self.queued_for = queued_for  # simulated seconds the task stays queued (None: for ever)
        self.then = then
        self.refuse = refuse
        self.at_handoff = at_handoff
        self.after_cancel = after_cancel
        self.started = None
        self.cancelled = []
        self.reads_after_watch = 0
        self.watch_over = False

    def submit_task(self, **kwargs):
        if self.refuse is not None:
            raise self.refuse
        self.started = self.clock.now
        return "rp-1"

    def query_result(self, task_id):
        self.clock.now += _STEP
        if self.cancelled:
            return self.after_cancel or {"status": "failed", "error": "cancelled", "queued": False, "audio_urls": []}
        if self.watch_over and self.at_handoff is not None:
            return self.at_handoff
        if self.queued_for is None or self.clock.now - self.started < self.queued_for:
            return {"status": "pending", "queued": True, "audio_urls": []}
        if self.then == "completed":
            return {"status": "completed", "queued": False, "audio_urls": ["https://rp.test/a.wav"]}
        return {"status": "pending", "queued": False, "audio_urls": []}

    def live_workers(self):
        return self.live

    def cancel(self, task_id):
        self.cancelled.append(task_id)

    def download_audio(self, url):
        return WAV


class _FakeModal:
    def __init__(self, *, refuse=None):
        self.refuse = refuse
        self.spawned = []

    def submit_song(self, job_id, **kwargs):
        if self.refuse is not None:
            raise self.refuse
        self.spawned.append(job_id)
        return "fc-1"

    def result(self, call_id):
        return {"status": "completed", "clips": [{"format": "wav", "bytes": WAV}, {"format": "wav", "bytes": WAV}]}

    def cancel(self, call_id):
        pass


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    # Only the processor's own clock: the event loop keeps the real one.
    monkeypatch.setattr(processor_module, "time", SimpleNamespace(monotonic=clock.monotonic))
    return clock


@pytest.fixture
def storage(monkeypatch, tmp_path):
    from acemusic.storage import get_storage_backend

    monkeypatch.setenv("ACEMUSIC_STORAGE_BACKEND", "local")
    monkeypatch.setenv("ACEMUSIC_STORAGE_LOCAL_ROOT", str(tmp_path / "storage"))
    return get_storage_backend()


def _processor(runpod, modal, storage, **overrides) -> JobProcessor:
    kwargs = dict(
        concurrency=0,
        client_factory=lambda: pytest.fail("a RunPod song must not use the local engine"),
        runpod_client_factory=lambda: runpod,
        storage_factory=lambda: storage,
        runpod_poll_interval=0.0,
        runpod_timeout=3600.0,
        runpod_queue_timeout=900.0,
        runpod_queue_grace=180.0,
        runpod_queue_check_interval=60.0,
        modal_client_factory=lambda: modal,
        modal_poll_interval=0.0,
        modal_failover=True,
        modal_models=frozenset({"turbo"}),
        modal_daily_job_cap=40,
        runpod_primary_model="turbo",
    )
    kwargs.update(overrides)
    return JobProcessor(**kwargs)


async def _runpod_job(email, **params) -> tuple[User, Job]:
    user = await make_user(email, credits_balance=10.0)
    workspace = Workspace(name="WS", user_id=user.id)
    await workspace.insert()
    job = await credits_service.charge_and_create(
        user_id=user.id,
        cost=1.0,
        action_type="song",
        create=lambda: Job(
            user_id=user.id,
            workspace_id=workspace.id,
            job_type="generate",
            compute_target="remote",
            input_params={"prompt": "Sunny pop", "mode": "song", "format": "wav", **params},
        ).insert(),
    )
    return user, job


async def _balance(user) -> float:
    return (await User.get(user.id)).credits_balance


class TestLiveWorkers:
    """What #918's watch counts as live, from RunPod's /health (docs: Initializing = pulling the image; Running =
    the cold start, the job and the idle timeout; Throttled = no free GPU on the host)."""

    @pytest.mark.parametrize(
        ("workers", "live"),
        [
            ({"initializing": 2}, 2),  # pulling the image
            ({"running": 1}, 1),  # booting (the 4-5 minute cold start) or making a song
            ({"idle": 1, "ready": 1}, 2),
            ({"throttled": 3, "unhealthy": 1}, 0),
            ({}, 0),
        ],
    )
    def test_pulling_and_booting_workers_are_live_throttled_ones_are_not(self, monkeypatch, workers, live):
        client = RunPodClient(endpoint_id="e", api_key="k")
        monkeypatch.setattr(client, "health_details", lambda timeout=5.0: {"workers": workers})
        assert client.live_workers() == live


@pytest.mark.integration
class TestWhenItMoves:
    async def test_a_worker_booting_for_five_minutes_never_moves_the_song(self, mongo_db, storage, clock):
        user, job = await _runpod_job("fo-booting@example.com")
        runpod = _FakeRunPod(clock, live=1, queued_for=300.0)  # initializing, then running: live all along
        modal = _FakeModal()
        out = await _processor(runpod, modal, storage)._handle_generate(job)
        assert len(out["clip_ids"]) == 1
        assert modal.spawned == [] and runpod.cancelled == []
        assert (await Job.get(job.id)).compute_target == "remote"

    async def test_only_throttled_workers_for_180_seconds_moves_it_to_modal(self, mongo_db, storage, clock):
        user, job = await _runpod_job("fo-throttled@example.com")
        runpod = _FakeRunPod(clock, live=0, queued_for=None)
        modal = _FakeModal()
        await _processor(runpod, modal, storage)._process_job(job)

        saved = await Job.get(job.id)
        assert saved.status == JobStatus.COMPLETED
        assert (saved.compute_target, saved.failover_from) == ("modal", "remote")
        assert saved.failover_at is not None and saved.modal_call_id == "fc-1"
        assert runpod.cancelled == ["rp-1"] and modal.spawned == [str(job.id)]
        moved_after = clock.now - runpod.started
        assert 180.0 <= moved_after < 300.0, moved_after  # three checks a minute apart, then the move
        assert await Clip.find(Clip.user_id == user.id).count() == 2
        assert await _balance(user) == 9.0  # charged once, when the job was made

    async def test_a_refused_submit_moves_it_with_nothing_to_cancel(self, mongo_db, storage, clock):
        _, job = await _runpod_job("fo-refused@example.com")
        runpod = _FakeRunPod(clock, live=0, queued_for=None, refuse=RunPodError("no balance", status_code=402))
        modal = _FakeModal()
        await _processor(runpod, modal, storage)._process_job(job)
        assert (await Job.get(job.id)).status == JobStatus.COMPLETED
        assert modal.spawned == [str(job.id)] and runpod.cancelled == []

    async def test_with_the_failover_off_it_fails_and_is_refunded_as_before(self, mongo_db, storage, clock):
        user, job = await _runpod_job("fo-off@example.com")
        runpod = _FakeRunPod(clock, live=0, queued_for=None)
        modal = _FakeModal()
        await _processor(runpod, modal, storage, modal_failover=False)._process_job(job)
        saved = await Job.get(job.id)
        assert saved.status == JobStatus.FAILED and COMPUTE_UNAVAILABLE_MESSAGE in saved.error
        assert saved.compute_target == "remote" and modal.spawned == []
        assert runpod.cancelled == ["rp-1"]
        assert await _balance(user) == 10.0


@pytest.mark.integration
class TestNeverTwice:
    async def test_a_task_a_worker_took_meanwhile_stays_on_runpod(self, mongo_db, storage, clock):
        _, job = await _runpod_job("fo-race-running@example.com")

        class _TakenAtTheLastMoment(_FakeRunPod):
            """The watch gives up at 185 s; a worker takes the task just then, runs it a minute and finishes."""

            def query_result(self, task_id):
                elapsed = self.clock.now - self.started
                if elapsed >= 185:
                    self.clock.now += _STEP
                    if elapsed < 250:
                        return {"status": "pending", "queued": False, "audio_urls": []}  # running
                    return {"status": "completed", "queued": False, "audio_urls": ["https://rp.test/a.wav"]}
                return super().query_result(task_id)

        runpod = _TakenAtTheLastMoment(clock, live=0, queued_for=None)
        modal = _FakeModal()
        out = await _processor(runpod, modal, storage)._handle_generate(job)
        assert len(out["clip_ids"]) == 1
        assert modal.spawned == [] and runpod.cancelled == []
        assert (await Job.get(job.id)).compute_target == "remote"

    async def test_a_task_that_finished_as_it_was_cancelled_is_used(self, mongo_db, storage, clock):
        _, job = await _runpod_job("fo-race-done@example.com")
        done = {"status": "completed", "queued": False, "audio_urls": ["https://rp.test/a.wav"]}
        runpod = _FakeRunPod(clock, live=0, queued_for=None, after_cancel=done)
        modal = _FakeModal()
        out = await _processor(runpod, modal, storage)._handle_generate(job)
        assert len(out["clip_ids"]) == 1
        assert runpod.cancelled == ["rp-1"] and modal.spawned == []

    async def test_a_task_whose_cancel_fails_stays_on_runpod(self, mongo_db, storage, clock):
        _, job = await _runpod_job("fo-cancel-fails@example.com")
        done = {"status": "completed", "queued": False, "audio_urls": ["https://rp.test/a.wav"]}

        class _CancelFails(_FakeRunPod):
            cancel_tries = 0
            reads_after = 0

            def cancel(self, task_id):
                self.cancel_tries += 1
                raise RunPodError("cancel failed", status_code=500)

            def query_result(self, task_id):
                if not self.cancel_tries:
                    return super().query_result(task_id)
                self.clock.now += _STEP
                self.reads_after += 1
                return done if self.reads_after >= 3 else {"status": "pending", "queued": True, "audio_urls": []}

        runpod = _CancelFails(clock, live=0, queued_for=None)
        modal = _FakeModal()
        out = await _processor(runpod, modal, storage)._handle_generate(job)
        assert len(out["clip_ids"]) == 1
        assert runpod.cancel_tries == 1 and modal.spawned == []
        assert (await Job.get(job.id)).compute_target == "remote"

    async def test_a_task_unreadable_after_its_cancel_stays_on_runpod(self, mongo_db, storage, clock):
        _, job = await _runpod_job("fo-unreadable@example.com")
        done = {"status": "completed", "queued": False, "audio_urls": ["https://rp.test/a.wav"]}

        class _Unreadable(_FakeRunPod):
            reads_after = 0

            def query_result(self, task_id):
                if not self.cancelled:
                    return super().query_result(task_id)
                self.clock.now += _STEP
                self.reads_after += 1
                if self.reads_after == 1:
                    raise RunPodError("status unavailable", status_code=503)
                return done

        runpod = _Unreadable(clock, live=0, queued_for=None)
        modal = _FakeModal()
        out = await _processor(runpod, modal, storage)._handle_generate(job)
        assert len(out["clip_ids"]) == 1
        assert runpod.cancelled == ["rp-1"] and modal.spawned == []
        assert (await Job.get(job.id)).compute_target == "remote"

    async def test_a_shutdown_during_the_handoff_cancels_the_runpod_task(self, mongo_db, storage, clock):
        _, job = await _runpod_job("fo-handoff-stop@example.com")

        class _StoppedAtTheHandoff(_FakeRunPod):
            def query_result(self, task_id):
                if self.clock.now - self.started >= 185:
                    raise asyncio.CancelledError
                return super().query_result(task_id)

        runpod = _StoppedAtTheHandoff(clock, live=0, queued_for=None)
        modal = _FakeModal()
        with pytest.raises(asyncio.CancelledError):
            await _processor(runpod, modal, storage)._handle_generate(job)
        assert runpod.cancelled == ["rp-1"] and modal.spawned == []
        assert (await Job.get(job.id)).compute_target == "remote"


@pytest.mark.integration
class TestWhenItDoesNotMove:
    async def test_over_the_daily_cap_it_fails_refunded_and_says_so_once(self, mongo_db, storage, clock, caplog):
        caplog.set_level(logging.ERROR)
        user, job = await _runpod_job("fo-cap@example.com")
        processor = _processor(
            _FakeRunPod(clock, live=0, queued_for=None), _FakeModal(), storage, modal_daily_job_cap=0
        )
        await processor._process_job(job)
        assert (await Job.get(job.id)).status == JobStatus.FAILED
        assert await _balance(user) == 10.0
        _, second = await _runpod_job("fo-cap-2@example.com")
        processor._runpod_client_factory = lambda: _FakeRunPod(clock, live=0, queued_for=None)
        await processor._process_job(second)
        assert caplog.text.count("Modal's daily cap (0 songs) is reached") == 1

    async def test_a_move_takes_one_of_the_days_places(self, mongo_db, storage, clock):
        _, job = await _runpod_job("fo-place@example.com")
        processor = _processor(
            _FakeRunPod(clock, live=0, queued_for=None), _FakeModal(), storage, modal_daily_job_cap=1
        )
        await processor._process_job(job)
        assert (await Job.get(job.id)).status == JobStatus.COMPLETED
        assert await modal_songs.sent_today() == 1
        user, second = await _runpod_job("fo-place-2@example.com")
        processor._runpod_client_factory = lambda: _FakeRunPod(clock, live=0, queued_for=None)
        await processor._process_job(second)
        saved = await Job.get(second.id)
        assert saved.status == JobStatus.FAILED and saved.compute_target == "remote"
        assert await _balance(user) == 10.0

    async def test_a_model_modal_does_not_have_is_not_moved(self, mongo_db, storage, clock):
        user, job = await _runpod_job("fo-model@example.com", model="xl-turbo")
        modal = _FakeModal()
        await _processor(_FakeRunPod(clock, live=0, queued_for=None), modal, storage)._process_job(job)
        assert (await Job.get(job.id)).status == JobStatus.FAILED and modal.spawned == []
        assert await _balance(user) == 10.0

    async def test_a_sound_is_not_moved(self, mongo_db, storage, clock):
        _, job = await _runpod_job("fo-sound@example.com", mode="sound", sound_type="one-shot")
        modal = _FakeModal()
        await _processor(_FakeRunPod(clock, live=0, queued_for=None), modal, storage)._process_job(job)
        assert (await Job.get(job.id)).status == JobStatus.FAILED and modal.spawned == []

    async def test_modal_refusing_for_budget_after_the_move_fails_refunded_once(self, mongo_db, storage, clock, caplog):
        caplog.set_level(logging.ERROR)
        user, job = await _runpod_job("fo-budget@example.com")
        modal = _FakeModal(refuse=ModalRefusedError("Modal refused the song: ResourceExhaustedError", budget=True))
        await _processor(_FakeRunPod(clock, live=0, queued_for=None), modal, storage)._process_job(job)
        saved = await Job.get(job.id)
        assert saved.status == JobStatus.FAILED and COMPUTE_UNAVAILABLE_MESSAGE in saved.error
        assert saved.compute_target == "modal"
        assert await _balance(user) == 10.0
        await credits_service.refund_failed_job(saved)  # a second refund pays nothing
        assert await _balance(user) == 10.0
        assert "Modal refused a song for its budget or quota" in caplog.text
