"""Modal as the backup song engine, the API's side: the client, the settings, the forced-users route and the job.

Nothing here calls Modal: the client runs on a fake of the ``modal`` module, built from the calls Modal's docs give
(``Client.from_credentials``, ``Function.from_name(...).spawn``, ``FunctionCall.from_id(...).get(timeout=0)`` /
``.cancel()``, ``exception.ResourceExhaustedError``), and the processor on a fake client. The tests marked
``integration`` use the local MongoDB.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from types import SimpleNamespace

import httpx
import pytest
from beanie import PydanticObjectId
from fastapi import HTTPException
from pymongo.errors import DuplicateKeyError

from acemusic.api.auth.tokens import create_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import Clip, Job, JobStatus, User, Workspace
from acemusic.api.services import credits as credits_service, modal_songs
from acemusic.api.services.tiers import PRO
from acemusic.api.settings import ApiSettings
from acemusic.api.tasks.common import COMPUTE_UNAVAILABLE_MESSAGE
from acemusic.api.tasks.processor import JobProcessor
from acemusic.modal_client import ModalClient, ModalError, ModalRefusedError
from tests.users import make_user

TOKEN_ID = "ak-test-not-real"
TOKEN_SECRET = "as-test-not-real"
WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 40


# ---------------------------------------------------------------------------
# The client, on a fake of the modal module
# ---------------------------------------------------------------------------


class ResourceExhaustedError(Exception):
    """Modal's quota or budget refusal (``modal.exception.ResourceExhaustedError``)."""


class AuthError(Exception):
    pass


class _FakeSdk:
    """The parts of ``modal`` the client uses, recording what it was asked."""

    def __init__(self, *, spawn_error=None, get=None, cancel_error=None):
        self.spawn_error = spawn_error
        self.get = get if get is not None else (lambda: {"status": "completed", "clips": []})
        self.cancel_error = cancel_error
        self.credentials = []
        self.looked_up = []
        self.spawned = []
        self.cancelled = []
        sdk = self
        self.exception = SimpleNamespace(ResourceExhaustedError=ResourceExhaustedError)

        class Client:
            @staticmethod
            def from_credentials(token_id, token_secret):
                sdk.credentials.append((token_id, token_secret))
                return "client"

        class Function:
            @staticmethod
            def from_name(app, name, client=None):
                sdk.looked_up.append((app, name, client))

                class _Fn:
                    @staticmethod
                    def spawn(*args):
                        if sdk.spawn_error is not None:
                            raise sdk.spawn_error
                        sdk.spawned.append(args)
                        return SimpleNamespace(object_id="fc-1")

                return _Fn

        class FunctionCall:
            @staticmethod
            def from_id(call_id, client=None):
                class _Call:
                    @staticmethod
                    def get(timeout=None):
                        assert timeout == 0, "a result read never waits"
                        return sdk.get()

                    @staticmethod
                    def cancel():
                        if sdk.cancel_error is not None:
                            raise sdk.cancel_error
                        sdk.cancelled.append(call_id)

                return _Call

        self.Client, self.Function, self.FunctionCall = Client, Function, FunctionCall


def _client(sdk) -> ModalClient:
    return ModalClient(TOKEN_ID, TOKEN_SECRET, app="ams-songs-backup", function="generate", sdk=sdk)


class TestClient:
    def test_a_song_is_spawned_with_the_settings_token_and_the_release_task_input(self):
        sdk = _FakeSdk()
        call_id = _client(sdk).submit_song("job-1", prompt="Sunny pop", lyrics="la", format="flac", model="turbo")
        assert call_id == "fc-1"
        assert sdk.credentials == [(TOKEN_ID, TOKEN_SECRET)]
        assert sdk.looked_up == [("ams-songs-backup", "generate", "client")]
        job_input, job_id = sdk.spawned[0]
        assert job_id == "job-1"
        assert job_input["prompt"] == "Sunny pop" and job_input["audio_format"] == "flac"
        assert job_input["batch_size"] == 2

    def test_a_budget_or_quota_refusal_is_marked_as_such(self):
        with pytest.raises(ModalRefusedError) as exc:
            _client(_FakeSdk(spawn_error=ResourceExhaustedError("workspace over budget"))).spawn({}, "j")
        assert exc.value.budget
        assert str(exc.value) == "Modal refused the song: ResourceExhaustedError"

    @pytest.mark.parametrize("error", [AuthError(f"bad token {TOKEN_SECRET}"), ConnectionError("down")])
    def test_any_other_refusal_at_the_start_is_a_refusal_naming_only_its_kind(self, error):
        with pytest.raises(ModalRefusedError) as exc:
            _client(_FakeSdk(spawn_error=error)).spawn({}, "j")
        assert not exc.value.budget
        assert TOKEN_SECRET not in str(exc.value) and exc.value.__cause__ is None

    def test_a_running_call_has_no_result_yet(self):
        def running():
            raise TimeoutError

        assert _client(_FakeSdk(get=running)).result("fc-1") is None

    def test_a_finished_call_returns_the_functions_answer(self):
        answer = {"status": "completed", "clips": [{"format": "wav", "bytes": WAV}]}
        assert _client(_FakeSdk(get=lambda: answer)).result("fc-1") == answer

    @pytest.mark.parametrize("get", [lambda: (_ for _ in ()).throw(RuntimeError("expired")), lambda: "not a dict"])
    def test_an_unreadable_result_is_a_modal_error(self, get):
        with pytest.raises(ModalError):
            _client(_FakeSdk(get=get)).result("fc-1")

    def test_cancel_never_raises(self, caplog):
        sdk = _FakeSdk(cancel_error=ConnectionError("down"))
        _client(sdk).cancel("fc-1")
        assert "Could not cancel Modal call fc-1" in caplog.text

    def test_the_token_never_appears_in_repr_or_logs(self, caplog):
        client = _client(_FakeSdk(spawn_error=AuthError(TOKEN_SECRET)))
        with pytest.raises(ModalRefusedError):
            client.spawn({}, "j")
        assert TOKEN_SECRET not in repr(client) and TOKEN_SECRET not in caplog.text

    def test_it_needs_both_halves_of_the_token(self):
        with pytest.raises(ValueError):
            ModalClient(TOKEN_ID, "", app="a", function="f", sdk=_FakeSdk())


class TestSettings:
    def test_off_until_both_halves_of_the_token_are_set(self):
        assert not ApiSettings(_env_file=None).modal_ready
        assert not ApiSettings(_env_file=None, modal_token_id=TOKEN_ID).modal_ready
        assert ApiSettings(_env_file=None, modal_token_id=TOKEN_ID, modal_token_secret=TOKEN_SECRET).modal_ready

    def test_defaults_match_the_plan(self):
        s = ApiSettings(_env_file=None)
        assert (s.modal_app, s.modal_function) == ("ams-songs-backup", "generate")
        assert (s.modal_daily_job_cap, s.modal_timeout) == (40, 900.0)
        assert s.modal_force_user_set == frozenset()

    def test_forced_users_are_a_comma_separated_list(self):
        assert ApiSettings(_env_file=None, modal_force_user_ids=" a, b ,,").modal_force_user_set == {"a", "b"}

    def test_the_startup_line_never_shows_the_token(self, caplog):
        caplog.set_level(logging.INFO)
        modal_songs.log_at_startup(
            ApiSettings(_env_file=None, modal_token_id=TOKEN_ID, modal_token_secret=TOKEN_SECRET)
        )
        assert "Modal: ready" in caplog.text and TOKEN_SECRET not in caplog.text and TOKEN_ID not in caplog.text

    def test_only_a_listed_users_song_without_a_voice_is_forced(self):
        s = ApiSettings(_env_file=None, modal_force_user_ids="u1")
        assert modal_songs.forced(s, "u1", mode="song", voice_model_id=None)
        assert not modal_songs.forced(s, "u2", mode="song", voice_model_id=None)
        assert not modal_songs.forced(s, "u1", mode="sound", voice_model_id=None)
        assert not modal_songs.forced(s, "u1", mode="song", voice_model_id="v1")


# ---------------------------------------------------------------------------
# The route: a listed user's song goes to Modal, checked before the charge
# ---------------------------------------------------------------------------


@pytest.fixture
def settings(mongo_db, mongo_settings) -> ApiSettings:
    return mongo_settings.model_copy(
        update={
            "jwt_secret_key": "test-secret-key-at-least-32-bytes-long-xx",
            "job_processor_enabled": False,
            **ApiSettings(_env_file=None, modal_token_id=TOKEN_ID, modal_token_secret=TOKEN_SECRET).model_dump(
                include={"modal_token_id", "modal_token_secret"}
            ),
        }
    )


async def _post(settings, user, **body):
    token = create_access_token(
        user_id=str(user.id), email=user.email, subscription_tier=user.subscription_tier, settings=settings
    )
    transport = httpx.ASGITransport(app=create_app(settings))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        return await ac.post(
            f"{API_V1_PREFIX}/generate",
            json={"prompt": "Sunny pop", "lyrics": "la la la", **body},
            headers={"Authorization": f"Bearer {token}"},
        )


async def _balance(user) -> float:
    return (await User.get(user.id)).credits_balance


async def _race_for_the_days_first_place(settings, monkeypatch, *, cap: int) -> bool:
    """One song takes a place while another makes the day's counter first, between its read and its insert.

    True when the song got its place."""
    real = modal_songs._counts()
    raced = []

    class _Raced:
        async def find_one_and_update(self, query, update, upsert=False):
            if upsert and not raced:
                raced.append(query["_id"])
                await real.insert_one({"_id": query["_id"], "sent": 1})
                raise DuplicateKeyError("E11000 duplicate key error")
            return await real.find_one_and_update(query, update, upsert=upsert)

        def __getattr__(self, name):
            return getattr(real, name)

    monkeypatch.setattr(modal_songs, "_counts", _Raced)
    try:
        async with modal_songs.daily_place(settings.model_copy(update={"modal_daily_job_cap": cap})):
            pass
    except HTTPException as exc:
        assert exc.status_code == 503
        return False
    assert raced, "the race was not run"
    return True


@pytest.mark.integration
class TestRoute:
    async def test_a_listed_users_song_goes_to_modal_at_the_usual_price(self, settings):
        user = await make_user("modal-forced@example.com", tier=PRO, credits_balance=10.0)
        resp = await _post(settings.model_copy(update={"modal_force_user_ids": str(user.id)}), user)
        assert resp.status_code == 202, resp.text
        job = await Job.get(PydanticObjectId(resp.json()["job_id"]))
        assert job.compute_target == "modal"
        assert await _balance(user) == 10.0 - credits_service.get_cost("song")

    async def test_over_the_daily_cap_it_is_refused_before_the_charge(self, settings):
        user = await make_user("modal-cap@example.com", tier=PRO, credits_balance=10.0)
        capped = settings.model_copy(update={"modal_force_user_ids": str(user.id), "modal_daily_job_cap": 1})
        assert (await _post(capped, user)).status_code == 202
        resp = await _post(capped, user)
        assert resp.status_code == 503
        assert "charged" in resp.json()["detail"]
        assert await _balance(user) == 10.0 - credits_service.get_cost("song")

    async def test_a_model_modal_has_not_loaded_is_refused_before_the_charge(self, settings):
        user = await make_user("modal-base@example.com", tier=PRO, credits_balance=10.0)
        resp = await _post(settings.model_copy(update={"modal_force_user_ids": str(user.id)}), user, model="base")
        assert resp.status_code == 503
        assert "base" in resp.json()["detail"] and "charged" in resp.json()["detail"]
        assert await _balance(user) == 10.0
        assert await Job.find(Job.user_id == user.id).count() == 0
        assert await modal_songs.sent_today() == 0

    async def test_a_model_modal_has_loaded_goes_to_modal(self, settings):
        user = await make_user("modal-turbo@example.com", tier=PRO, credits_balance=10.0)
        resp = await _post(settings.model_copy(update={"modal_force_user_ids": str(user.id)}), user, model="turbo")
        assert resp.status_code == 202, resp.text

    async def test_a_burst_cannot_pass_the_daily_cap(self, settings):
        user = await make_user("modal-burst@example.com", tier=PRO, credits_balance=20.0)
        capped = settings.model_copy(update={"modal_force_user_ids": str(user.id), "modal_daily_job_cap": 2})
        answers = await asyncio.gather(*(_post(capped, user) for _ in range(6)))
        assert sorted(resp.status_code for resp in answers) == [202, 202, 503, 503, 503, 503]
        assert await modal_songs.sent_today() == 2
        assert await Job.find(Job.user_id == user.id).count() == 2

    async def test_the_days_first_two_songs_racing_both_get_a_place(self, settings, monkeypatch):
        assert await _race_for_the_days_first_place(settings, monkeypatch, cap=40)
        assert await modal_songs.sent_today() == 2

    async def test_a_song_losing_that_race_at_the_cap_is_still_refused(self, settings, monkeypatch):
        assert not await _race_for_the_days_first_place(settings, monkeypatch, cap=1)
        assert await modal_songs.sent_today() == 1

    async def test_a_refused_charge_gives_its_place_back(self, settings):
        broke = await make_user("modal-broke@example.com", tier=PRO, credits_balance=0.0)
        paying = await make_user("modal-paying@example.com", tier=PRO, credits_balance=10.0)
        capped = settings.model_copy(
            update={"modal_force_user_ids": f"{broke.id},{paying.id}", "modal_daily_job_cap": 1}
        )
        assert (await _post(capped, broke)).status_code == 402
        assert await modal_songs.sent_today() == 0
        assert (await _post(capped, paying)).status_code == 202
        assert await modal_songs.sent_today() == 1

    async def test_a_zero_cap_refuses_every_song(self, settings):
        user = await make_user("modal-zero@example.com", tier=PRO, credits_balance=10.0)
        zero = settings.model_copy(update={"modal_force_user_ids": str(user.id), "modal_daily_job_cap": 0})
        assert (await _post(zero, user)).status_code == 503
        assert await _balance(user) == 10.0

    async def test_without_a_token_it_is_refused_before_the_charge(self, settings):
        user = await make_user("modal-notoken@example.com", tier=PRO, credits_balance=10.0)
        no_token = settings.model_copy(
            update={"modal_force_user_ids": str(user.id), "modal_token_id": None, "modal_token_secret": None}
        )
        assert (await _post(no_token, user)).status_code == 503
        assert await _balance(user) == 10.0

    async def test_the_status_says_modal(self, settings):
        user = await make_user("modal-status@example.com", tier=PRO, credits_balance=10.0)
        forced = settings.model_copy(update={"modal_force_user_ids": str(user.id)})
        job_id = (await _post(forced, user)).json()["job_id"]
        token = create_access_token(
            user_id=str(user.id), email=user.email, subscription_tier=user.subscription_tier, settings=forced
        )
        transport = httpx.ASGITransport(app=create_app(forced))
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            resp = await ac.get(f"{API_V1_PREFIX}/jobs/{job_id}/status", headers={"Authorization": f"Bearer {token}"})
        assert resp.status_code == 200, resp.text
        assert resp.json()["compute_target"] == "modal"


# ---------------------------------------------------------------------------
# The job: spawn, poll, store; a refusal fails it, refunded
# ---------------------------------------------------------------------------


class _FakeModal:
    """A ModalClient stand-in: the song is ready on the second read unless told otherwise."""

    def __init__(self, *, refuse=None, outcome="completed", fail_reads=False, never_done=False):
        self.refuse = refuse
        self.outcome = outcome
        self.fail_reads = fail_reads
        self.never_done = never_done
        self.spawned = []
        self.reads = 0
        self.cancelled = []

    def submit_song(self, job_id, **kwargs):
        if self.refuse is not None:
            raise self.refuse
        self.spawned.append((job_id, kwargs))
        return "fc-1"

    def result(self, call_id):
        self.reads += 1
        if self.fail_reads:
            raise ModalError("Modal result unavailable: OutputExpiredError")
        if self.never_done or self.reads == 1:
            return None
        if self.outcome == "failed":
            return {"status": "failed", "error": "The worker could not make the song."}
        return {"status": "completed", "clips": [{"format": "wav", "bytes": WAV}, {"format": "wav", "bytes": WAV}]}

    def cancel(self, call_id):
        self.cancelled.append(call_id)


@pytest.fixture
def storage(monkeypatch, tmp_path):
    from acemusic.storage import get_storage_backend

    monkeypatch.setenv("ACEMUSIC_STORAGE_BACKEND", "local")
    monkeypatch.setenv("ACEMUSIC_STORAGE_LOCAL_ROOT", str(tmp_path / "storage"))
    return get_storage_backend()


def _processor(modal, storage, **overrides) -> JobProcessor:
    kwargs = dict(
        concurrency=0,
        client_factory=lambda: pytest.fail("a Modal job must not use our engine"),
        runpod_client_factory=lambda: pytest.fail("a Modal job must not use RunPod"),
        storage_factory=lambda: storage,
        modal_client_factory=lambda: modal,
        modal_poll_interval=0.01,
        modal_timeout=5.0,
    )
    kwargs.update(overrides)
    return JobProcessor(**kwargs)


async def _modal_job(email) -> tuple[User, Job]:
    user = await make_user(email, tier=PRO, credits_balance=10.0)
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
            compute_target="modal",
            input_params={"prompt": "Sunny pop", "lyrics": "la la", "format": "wav"},
        ).insert(),
    )
    return user, job


@pytest.mark.integration
class TestJob:
    async def test_a_song_is_made_on_modal_and_both_clips_stored(self, mongo_db, storage):
        user, job = await _modal_job("modal-made@example.com")
        modal = _FakeModal()
        out = await _processor(modal, storage)._handle_generate(job)
        assert len(out["clip_ids"]) == 2
        clip = await Clip.get(PydanticObjectId(out["clip_ids"][0]))
        assert storage.download(clip.file_path) == WAV and clip.format == "wav"
        assert modal.spawned[0][0] == str(job.id) and modal.spawned[0][1]["prompt"] == "Sunny pop"
        assert (await Job.get(job.id)).modal_call_id == "fc-1"

    async def test_a_requeued_job_reads_its_call_without_spawning_again(self, mongo_db, storage):
        _, job = await _modal_job("modal-resume@example.com")
        await job.set({Job.modal_call_id: "fc-earlier"})
        modal = _FakeModal()
        await _processor(modal, storage)._handle_generate(job)
        assert modal.spawned == []

    async def test_a_job_requeued_after_its_clips_were_stored_stores_none_twice(self, mongo_db, storage):
        user, job = await _modal_job("modal-recover-all@example.com")
        modal = _FakeModal()
        first = await _processor(modal, storage)._handle_generate(job)
        again = await _processor(modal, storage)._handle_generate(await Job.get(job.id))
        assert again["clip_ids"] == first["clip_ids"]
        assert await Clip.find(Clip.user_id == user.id).count() == 2
        assert len(modal.spawned) == 1

    async def test_a_job_requeued_between_its_clips_stores_only_the_missing_one(self, mongo_db, storage):
        user, job = await _modal_job("modal-recover-one@example.com")
        modal = _FakeModal()
        first = await _processor(modal, storage)._handle_generate(job)
        await (await Clip.get(PydanticObjectId(first["clip_ids"][1]))).delete()
        again = await _processor(modal, storage)._handle_generate(await Job.get(job.id))
        assert again["clip_ids"] == first["clip_ids"]
        assert await Clip.find(Clip.user_id == user.id).count() == 2
        saved = await Job.get(job.id)
        assert [entry["task_id"] for entry in saved.provider_clips] == ["fc-1#0", "fc-1#1"]

    async def test_a_budget_refusal_fails_cleanly_refunded_and_says_budget(self, mongo_db, storage, caplog):
        caplog.set_level(logging.ERROR)
        user, job = await _modal_job("modal-budget@example.com")
        modal = _FakeModal(refuse=ModalRefusedError("Modal refused the song: ResourceExhaustedError", budget=True))
        await _processor(modal, storage)._process_job(job)
        saved = await Job.get(job.id)
        assert saved.status == JobStatus.FAILED
        assert COMPUTE_UNAVAILABLE_MESSAGE in saved.error
        assert await _balance(user) == 10.0
        assert "Modal refused a song for its budget or quota" in caplog.text
        assert "Sunny pop" not in caplog.text and "la la" not in caplog.text
        assert modal.reads == 0 and modal.cancelled == []  # nothing ran: no polling, no retry, nothing to cancel

    async def test_another_refusal_also_fails_cleanly_and_refunded(self, mongo_db, storage, caplog):
        caplog.set_level(logging.ERROR)
        user, job = await _modal_job("modal-refused@example.com")
        await _processor(
            _FakeModal(refuse=ModalRefusedError("Modal refused the song: AuthError")), storage
        )._process_job(job)
        assert (await Job.get(job.id)).status == JobStatus.FAILED
        assert await _balance(user) == 10.0
        assert "Modal refused a song (job" in caplog.text and "AuthError" in caplog.text

    async def test_a_failed_song_is_refunded_and_cancelled(self, mongo_db, storage):
        user, job = await _modal_job("modal-failed@example.com")
        modal = _FakeModal(outcome="failed")
        await _processor(modal, storage)._process_job(job)
        assert (await Job.get(job.id)).status == JobStatus.FAILED
        assert await _balance(user) == 10.0
        assert await Clip.find(Clip.user_id == user.id).count() == 0

    async def test_an_unreadable_result_is_unavailable_refunded_and_cancelled(self, mongo_db, storage):
        user, job = await _modal_job("modal-unreadable@example.com")
        modal = _FakeModal(fail_reads=True)
        await _processor(modal, storage)._process_job(job)
        saved = await Job.get(job.id)
        assert saved.status == JobStatus.FAILED and COMPUTE_UNAVAILABLE_MESSAGE in saved.error
        assert await _balance(user) == 10.0
        assert modal.cancelled == ["fc-1"]

    async def test_a_song_still_running_at_the_timeout_is_cancelled_and_refunded(self, mongo_db, storage):
        user, job = await _modal_job("modal-timeout@example.com")
        modal = _FakeModal(never_done=True)
        await _processor(modal, storage, modal_timeout=0.05)._process_job(job)
        assert (await Job.get(job.id)).status == JobStatus.FAILED
        assert await _balance(user) == 10.0
        assert modal.cancelled == ["fc-1"]

    async def test_a_shutdown_leaves_the_call_running_for_the_requeued_job(self, mongo_db, storage):
        _, job = await _modal_job("modal-shutdown@example.com")

        class _Stopped(_FakeModal):
            def result(self, call_id):
                raise asyncio.CancelledError

        modal = _Stopped()
        with pytest.raises(asyncio.CancelledError):
            await _processor(modal, storage)._handle_generate(job)
        assert modal.cancelled == []
        assert (await Job.get(job.id)).modal_call_id == "fc-1"

    async def test_a_shutdown_during_the_spawn_keeps_the_call_for_the_requeued_job(self, mongo_db, storage):
        _, job = await _modal_job("modal-spawn-stop@example.com")
        started, release = threading.Event(), threading.Event()

        class _SlowSpawn(_FakeModal):
            def submit_song(self, job_id, **kwargs):
                started.set()
                release.wait(5)
                return super().submit_song(job_id, **kwargs)

        modal = _SlowSpawn()
        task = asyncio.ensure_future(_processor(modal, storage)._handle_generate(job))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0.05)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert (await Job.get(job.id)).modal_call_id == "fc-1"
        assert modal.cancelled == [] and modal.reads == 0

    async def test_a_spawned_call_that_cannot_be_saved_at_shutdown_is_cancelled(self, mongo_db, storage, monkeypatch):
        _, job = await _modal_job("modal-spawn-unsaved@example.com")
        started, release = threading.Event(), threading.Event()

        class _SlowSpawn(_FakeModal):
            def submit_song(self, job_id, **kwargs):
                started.set()
                release.wait(5)
                return super().submit_song(job_id, **kwargs)

        async def _no_save(self, *args, **kwargs):
            raise RuntimeError("database unreachable")

        modal = _SlowSpawn()
        task = asyncio.ensure_future(_processor(modal, storage)._handle_generate(job))
        await asyncio.to_thread(started.wait, 5)
        monkeypatch.setattr(Job, "set", _no_save)
        task.cancel()
        await asyncio.sleep(0.05)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert modal.cancelled == ["fc-1"]

    async def test_a_failed_clip_insert_leaves_no_stored_audio(self, mongo_db, storage, monkeypatch, tmp_path):
        _, job = await _modal_job("modal-insert-fails@example.com")

        async def _insert_fails(self, *args, **kwargs):
            raise RuntimeError("insert failed")

        monkeypatch.setattr(Clip, "insert", _insert_fails)
        with pytest.raises(RuntimeError, match="insert failed"):
            await _processor(_FakeModal(), storage)._handle_generate(job)
        root = tmp_path / "storage"
        assert not root.exists() or [path for path in root.rglob("*") if path.is_file()] == []

    async def test_without_a_token_a_routed_job_fails_unavailable_and_refunded(self, mongo_db, storage):
        user, job = await _modal_job("modal-unset@example.com")
        await _processor(None, storage, modal_client_factory=None)._process_job(job)
        saved = await Job.get(job.id)
        assert saved.status == JobStatus.FAILED and COMPUTE_UNAVAILABLE_MESSAGE in saved.error
        assert await _balance(user) == 10.0
