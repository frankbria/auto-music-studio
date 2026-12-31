"""Stems and MIDI on the RunPod worker: the switch, the routing, the processor's remote session and the job handlers.

The worker itself is ``docker/handler.py`` (``tests/test_docker_handler_extraction.py``); here RunPod, the staging
bucket and the worker's answers are stand-ins. The handler tests marked ``integration`` use the local MongoDB.
"""

from __future__ import annotations

import asyncio
import logging

import pytest
from beanie import PydanticObjectId
from beanie.operators import In

from acemusic.api.auth.tokens import create_access_token
from acemusic.api.main import API_V1_PREFIX, create_app
from acemusic.api.models import Clip, Job, User, Workspace
from acemusic.api.services import availability, credits as credits_service, extraction_modes
from acemusic.api.services.tiers import PRO
from acemusic.api.settings import ApiSettings
from acemusic.api.tasks import extraction as extraction_tasks
from acemusic.api.tasks.common import JobProcessingError
from acemusic.api.tasks.extraction import RemoteExtraction
from acemusic.api.tasks.processor import JobProcessor, RemoteExtractionClient
from acemusic.runpod_client import RunPodClient
from acemusic.storage import get_storage_backend
from tests.users import make_user

STEMS = ["drums", "bass", "other", "vocals"]
MIDI = ["melody", "chords", "drums", "bass"]

_REMOTE_READY = {
    "runpod_api_key": "k",
    "runpod_endpoint_id": "ep",
    "staging_bucket": "b",
    "staging_endpoint_url": "https://r2.example",
    "staging_access_key_id": "a",
    "staging_secret_access_key": "s",
}


# Collected before any fixture runs, so these are the real checks, not conftest's stand-ins.
_REAL_CHECKS = {name: getattr(availability, name) for name in ("stems_available", "midi_available")}


@pytest.fixture
def real_checks(monkeypatch):
    """The real availability checks, on a host without the stems or MIDI libraries."""
    for name, check in _REAL_CHECKS.items():
        monkeypatch.setattr(availability, name, check)
    monkeypatch.setattr(availability, "find_spec", lambda name: None)
    return availability


def _settings(**values) -> ApiSettings:
    return ApiSettings(_env_file=None, **values)


# ---------------------------------------------------------------------------
# Stand-ins
# ---------------------------------------------------------------------------


class _RunPod:
    """Answers a stems or MIDI task with links named by label."""

    def __init__(self, labels=STEMS, status="completed", error=None):
        self.labels = labels
        self.status = status
        self.error = error
        self.sent: list[dict] = []
        self.cancelled: list[str] = []

    def submit(self, input_params):
        self.sent.append(input_params)
        return f"rp-{len(self.sent)}"

    def submit_task(self, **kwargs):  # pragma: no cover - the extraction client must never use the ACE-Step path
        pytest.fail("a stems or MIDI job must be sent as given, not as ACE-Step /release_task fields")

    def query_result(self, task_id):
        if self.status != "completed":
            return {"status": self.status, "audio_urls": [], "error": self.error}
        files = {label: f"https://bucket.example/runpod/{task_id}/{label}" for label in self.labels}
        return {"status": "completed", "audio_urls": list(files.values()), "error": None, "files": files}

    def download_audio(self, url):
        return f"bytes of {url.rsplit('/', 1)[-1]}".encode()

    def live_workers(self):
        return 1

    def cancel(self, task_id):
        self.cancelled.append(task_id)


class _Stager:
    def __init__(self):
        self.staged: list[str] = []
        self.cleaned = 0

    def stage(self, path):
        self.staged.append(str(path))
        return f"https://r2.example/b/runpod/sources/job/{len(self.staged)}.wav?X-Amz-Signature=s"

    def cleanup(self):
        self.cleaned += 1


def _processor(runpod, stager, *, timeout=5.0, **overrides):
    kwargs = dict(
        concurrency=0,
        client_factory=lambda: pytest.fail("a remote stems or MIDI job must not use the local engine"),
        runpod_client_factory=lambda: runpod,
        source_stager_factory=lambda job_id: stager,
        runpod_poll_interval=0.01,
        runpod_timeout=timeout,
        storage_factory=lambda: "storage",
    )
    kwargs.update(overrides)
    return JobProcessor(**kwargs)


def _job(target="remote", job_type="stems"):
    return Job.model_construct(id=PydanticObjectId(), job_type=job_type, compute_target=target, input_params={})


# ---------------------------------------------------------------------------
# The switch
# ---------------------------------------------------------------------------


class TestSwitch:
    def test_off_by_default(self):
        assert not extraction_modes.remote_enabled(_settings(**_REMOTE_READY), "stems")
        assert not extraction_modes.remote_enabled(_settings(**_REMOTE_READY), "midi")

    def test_each_mode_switches_on_alone(self):
        settings = _settings(extraction_modes="stems", **_REMOTE_READY)
        assert extraction_modes.remote_enabled(settings, "stems")
        assert not extraction_modes.remote_enabled(settings, "midi")

    def test_names_are_trimmed_and_case_free(self):
        assert extraction_modes.parse(" Stems , MIDI ,")[0] == frozenset({"stems", "midi"})

    @pytest.mark.parametrize("missing", ["runpod_api_key", "staging_bucket"])
    def test_listed_but_no_worker_reach_stays_off(self, missing):
        values = {**_REMOTE_READY, missing: None}
        assert not extraction_modes.remote_enabled(_settings(extraction_modes="stems,midi", **values), "stems")

    def test_unknown_names_are_dropped_loudly(self, caplog):
        caplog.set_level(logging.INFO)
        extraction_modes.log_at_startup(_settings(extraction_modes="stems,daw", **_REMOTE_READY))
        assert "'daw' is not a stems or MIDI mode" in caplog.text
        assert "Stems and MIDI on the worker: stems" in caplog.text

    def test_listed_without_runpod_says_they_stay_off(self, caplog):
        extraction_modes.log_at_startup(_settings(extraction_modes="midi"))
        assert "they stay off" in caplog.text


class TestAvailability:
    """Conftest stands in for these checks; these tests use the real ones."""

    def test_without_libraries_or_switch_both_are_off(self, real_checks):
        assert not real_checks.stems_available(_settings(**_REMOTE_READY))
        assert not real_checks.midi_available(_settings(**_REMOTE_READY))
        assert not real_checks.stems_available()

    def test_switched_on_they_run_on_the_worker(self, real_checks):
        settings = _settings(extraction_modes="stems,midi", **_REMOTE_READY)
        assert real_checks.stems_available(settings)
        assert real_checks.midi_available(settings)

    def test_without_settings_only_this_host_counts(self, real_checks):
        # The DAW export asks this way until it runs on the worker too: it stays refused here.
        assert not real_checks.stems_available()
        assert not real_checks.midi_available()


class TestTheAppIsTold:
    """``GET /editing/modes`` lists stems and MIDI as they run, so the app shows them only then."""

    def _extraction(self, settings: ApiSettings) -> list[str]:
        from fastapi.testclient import TestClient

        settings = settings.model_copy(update={"job_processor_enabled": False})
        resp = TestClient(create_app(settings)).get(f"{API_V1_PREFIX}/editing/modes")
        assert resp.status_code == 200
        return resp.json()["extraction"]

    def test_off_lists_neither(self, real_checks):
        assert self._extraction(_settings(**_REMOTE_READY)) == []

    def test_stems_switched_on_is_listed_alone(self, real_checks):
        assert self._extraction(_settings(extraction_modes="stems", **_REMOTE_READY)) == ["stems"]

    def test_switched_on_without_the_worker_is_not_listed(self, real_checks):
        assert self._extraction(_settings(extraction_modes="stems,midi")) == []

    def test_both_switched_on_are_listed(self, real_checks):
        assert self._extraction(_settings(extraction_modes="stems,midi", **_REMOTE_READY)) == ["midi", "stems"]


# ---------------------------------------------------------------------------
# What is sent to the worker
# ---------------------------------------------------------------------------


class TestSentToTheWorker:
    def test_paths_become_links_and_the_input_is_sent_as_given(self):
        runpod, stager = _RunPod(), _Stager()
        client = RemoteExtractionClient(runpod, stager, "job")
        client.submit_task(
            worker_task="midi",
            src_audio_path="/tmp/song.wav",
            bpm=96.0,
            stem_paths={label: f"/tmp/{label}.wav" for label in STEMS},
        )
        sent = runpod.sent[0]
        assert sent["worker_task"] == "midi"
        assert sent["bpm"] == 96.0
        assert sent["src_audio_url"].startswith("https://r2.example/")
        assert set(sent["stem_urls"]) == set(STEMS)
        assert "src_audio_path" not in sent and "stem_paths" not in sent
        assert stager.staged == ["/tmp/song.wav", *(f"/tmp/{label}.wav" for label in STEMS)]

    async def test_run_returns_the_files_in_label_order(self):
        runpod = _RunPod(labels=["vocals", "drums", "bass", "other"])
        client = RemoteExtractionClient(runpod, _Stager(), "job")

        async def poll(remote, task_id):
            return remote.query_result(task_id)

        produced = await RemoteExtraction(client, poll).run("stems", STEMS, src_audio_path="/tmp/s.wav")
        assert [label for label, _ in produced] == STEMS
        assert produced[0] == ("drums", b"bytes of drums")

    async def test_a_failed_task_fails_the_job(self):
        client = RemoteExtractionClient(_RunPod(status="failed", error="Stems failed: bad audio"), _Stager(), "job")

        async def poll(remote, task_id):
            return remote.query_result(task_id)

        with pytest.raises(JobProcessingError, match="stems failed on the GPU worker: Stems failed: bad audio"):
            await RemoteExtraction(client, poll).run("stems", STEMS, src_audio_path="/tmp/s.wav")


class TestRunPodClientFiles:
    def _client(self, respx_mock, output):
        respx_mock.get("https://api.runpod.ai/v2/ep/status/j1").respond(json={"status": "COMPLETED", "output": output})
        return RunPodClient("ep", "key")

    def test_named_files_are_passed_on(self, respx_mock):
        output = {"status": "completed", "files": {"vocals": "https://b.example/v.wav"}, "audio_urls": []}
        assert self._client(respx_mock, output).query_result("j1")["files"] == {"vocals": "https://b.example/v.wav"}

    def test_a_song_has_no_files_key(self, respx_mock):
        assert "files" not in self._client(respx_mock, {"audio_urls": ["https://b.example/a.wav"]}).query_result("j1")

    def test_odd_entries_are_dropped(self, respx_mock):
        output = {"files": {"vocals": 3, "bass": "", "drums": "https://b.example/d.wav"}}
        assert self._client(respx_mock, output).query_result("j1")["files"] == {"drums": "https://b.example/d.wav"}


# ---------------------------------------------------------------------------
# The processor's remote session
# ---------------------------------------------------------------------------


async def _remote_handler(job, storage, remote=None):
    assert remote is not None
    produced = await remote.run("stems", STEMS, src_audio_path="/tmp/s.wav")
    return {"labels": [label for label, _ in produced]}


class TestProcessor:
    async def test_a_remote_job_goes_to_the_worker_and_is_cleaned_up(self):
        runpod, stager = _RunPod(), _Stager()
        out = await _processor(runpod, stager)._run_extraction_handler(_remote_handler, _job())
        assert out == {"labels": STEMS}
        assert stager.cleaned == 1
        assert runpod.cancelled == []

    async def test_a_local_job_never_touches_runpod(self):
        seen = {}

        async def local_handler(job, storage, remote=None):
            seen["remote"], seen["storage"] = remote, storage
            return {}

        await _processor(None, None, runpod_client_factory=None)._run_extraction_handler(local_handler, _job(None))
        assert seen == {"remote": None, "storage": "storage"}

    async def test_given_up_on_is_cancelled_at_runpod(self):
        runpod, stager = _RunPod(status="pending"), _Stager()
        with pytest.raises(JobProcessingError, match="Timed out"):
            await _processor(runpod, stager, timeout=0.05)._run_extraction_handler(_remote_handler, _job())
        assert runpod.cancelled == ["rp-1"]
        assert stager.cleaned == 1

    async def test_shutdown_cancels_and_cleans_up(self):
        runpod, stager = _RunPod(status="pending"), _Stager()
        task = asyncio.ensure_future(
            _processor(runpod, stager, timeout=60)._run_extraction_handler(_remote_handler, _job())
        )
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert runpod.cancelled == ["rp-1"]
        assert stager.cleaned == 1

    @pytest.mark.parametrize(
        ("overrides", "missing"),
        [({"runpod_client_factory": None}, "RunPod"), ({"source_stager_factory": None}, "source staging")],
    )
    async def test_remote_without_the_means_fails_clearly(self, overrides, missing):
        with pytest.raises(JobProcessingError, match=f"{missing} is not configured"):
            await _processor(_RunPod(), _Stager(), **overrides)._run_extraction_handler(_remote_handler, _job())

    def test_stems_and_midi_are_registered_with_the_extraction_wrapper(self):
        processor = _processor(_RunPod(), _Stager())
        for job_type in ("stems", "midi"):
            assert processor._handlers[job_type].func == processor._run_extraction_handler


# ---------------------------------------------------------------------------
# The job handlers on the worker path (MongoDB)
# ---------------------------------------------------------------------------


class _FakeRemote:
    """A RemoteExtraction stand-in that records what it was asked and answers with the given labels."""

    def __init__(self, labels):
        self.labels = labels
        self.calls: list[tuple[str, dict]] = []

    async def run(self, task, labels, **inputs):
        self.calls.append((task, inputs))
        return [(label, f"{task}:{label}".encode()) for label in labels if label in self.labels]


@pytest.fixture
def storage(monkeypatch, tmp_path):
    monkeypatch.setenv("ACEMUSIC_STORAGE_BACKEND", "local")
    monkeypatch.setenv("ACEMUSIC_STORAGE_LOCAL_ROOT", str(tmp_path / "storage"))
    return get_storage_backend()


async def _song(storage, email):
    user = await make_user(email, tier=PRO)
    workspace = Workspace(name="WS", user_id=user.id)
    await workspace.insert()
    clip_id = PydanticObjectId()
    clip = Clip(
        id=clip_id,
        user_id=user.id,
        workspace_id=workspace.id,
        file_path=f"{user.id}/{workspace.id}/clips/{clip_id}.wav",
        format="wav",
        duration=10.0,
        bpm=96,
    )
    storage.upload(clip.file_path, b"RIFF song")
    await clip.insert()
    job = Job(user_id=user.id, workspace_id=workspace.id, job_type="stems", input_params={"clip_id": str(clip.id)})
    return clip, job


async def _stem_children(clip):
    return await Clip.find(In(Clip.parent_clip_ids, [clip.id]), Clip.generation_mode == "stems").to_list()


@pytest.mark.integration
class TestStemsJob:
    async def test_four_stems_are_stored_as_child_clips(self, mongo_db, storage):
        clip, job = await _song(storage, "remote-stems@example.com")
        remote = _FakeRemote(STEMS)
        out = await extraction_tasks.process_stems_job(job, storage, remote=remote)
        assert len(out["clip_ids"]) == 4
        stems = await _stem_children(clip)
        assert sorted(s.stem_label for s in stems) == sorted(STEMS)
        # The song is untitled, so each stem is named for its part alone.
        assert {s.title for s in stems} == {"Vocals", "Drums", "Bass", "Other"}
        assert storage.download(next(s for s in stems if s.stem_label == "vocals").file_path) == b"stems:vocals"
        task, inputs = remote.calls[0]
        assert task == "stems" and inputs["src_audio_path"].endswith(".wav")

    async def test_an_incomplete_set_stores_nothing(self, mongo_db, storage):
        clip, job = await _song(storage, "remote-stems-partial@example.com")
        with pytest.raises(JobProcessingError, match="returned only drums, bass"):
            await extraction_tasks.process_stems_job(job, storage, remote=_FakeRemote(["drums", "bass"]))
        assert await _stem_children(clip) == []


@pytest.mark.integration
class TestMidiJob:
    async def test_without_stems_none_are_sent_and_none_are_saved(self, mongo_db, storage):
        clip, job = await _song(storage, "remote-midi@example.com")
        remote = _FakeRemote(MIDI)
        out = await extraction_tasks.process_midi_job(job, storage, remote=remote)
        assert set(out["midi_paths"]) == set(MIDI)
        task, inputs = remote.calls[0]
        assert task == "midi"
        assert inputs["bpm"] == 96.0
        assert "stem_paths" not in inputs
        # Buying MIDI never leaves a stem set on the clip.
        assert await _stem_children(clip) == []
        saved = await Clip.get(clip.id)
        assert storage.download(saved.midi_paths["melody"]) == b"midi:melody"

    async def test_an_incomplete_midi_set_stores_nothing(self, mongo_db, storage):
        clip, job = await _song(storage, "remote-midi-short@example.com")
        with pytest.raises(JobProcessingError, match="returned only drums, bass MIDI"):
            await extraction_tasks.process_midi_job(job, storage, remote=_FakeRemote(["drums", "bass"]))
        assert (await Clip.get(clip.id)).midi_paths in (None, {})

    async def test_stems_the_clip_has_are_sent_along(self, mongo_db, storage):
        clip, job = await _song(storage, "remote-midi-stems@example.com")
        for label in STEMS:
            child = Clip(
                user_id=clip.user_id,
                workspace_id=clip.workspace_id,
                file_path=f"{clip.user_id}/{clip.workspace_id}/clips/{PydanticObjectId()}.wav",
                title=label,
                format="wav",
                parent_clip_ids=[clip.id],
                generation_mode="stems",
            )
            storage.upload(child.file_path, f"stem {label}".encode())
            await child.insert()
        remote = _FakeRemote(MIDI)
        await extraction_tasks.process_midi_job(job, storage, remote=remote)
        stem_paths = remote.calls[0][1]["stem_paths"]
        assert set(stem_paths) == set(STEMS)

    async def test_an_incomplete_stem_set_is_not_sent(self, mongo_db, storage):
        clip, job = await _song(storage, "remote-midi-partial@example.com")
        child = Clip(
            user_id=clip.user_id,
            workspace_id=clip.workspace_id,
            file_path=f"{clip.user_id}/{clip.workspace_id}/clips/{PydanticObjectId()}.wav",
            title="vocals",
            format="wav",
            parent_clip_ids=[clip.id],
            generation_mode="stems",
        )
        storage.upload(child.file_path, b"stem")
        await child.insert()
        remote = _FakeRemote(MIDI)
        await extraction_tasks.process_midi_job(job, storage, remote=remote)
        assert "stem_paths" not in remote.calls[0][1]


# ---------------------------------------------------------------------------
# The routes: switched on, a job is charged 1 credit and routed to the worker (MongoDB)
# ---------------------------------------------------------------------------


@pytest.fixture
def remote_settings(mongo_db, mongo_settings) -> ApiSettings:
    return mongo_settings.model_copy(
        update={
            "jwt_secret_key": "test-secret-key-at-least-32-bytes-long-xx",
            "job_processor_enabled": False,
            "extraction_modes": "stems,midi",
            **_REMOTE_READY,
        }
    )


@pytest.mark.integration
@pytest.mark.parametrize(("path", "cost"), [("stems", credits_service.STEMS_COST), ("midi", credits_service.MIDI_COST)])
async def test_switched_on_the_job_is_charged_and_routed_to_the_worker(remote_settings, real_checks, path, cost):
    import httpx

    # real_checks: no stems or MIDI library on this host, so only the switch turns them on.
    user = await make_user(f"remote-route-{path}@example.com", tier=PRO)
    workspace = Workspace(name="WS", user_id=user.id)
    await workspace.insert()
    clip = Clip(
        user_id=user.id,
        workspace_id=workspace.id,
        file_path=f"{user.id}/{workspace.id}/clips/{PydanticObjectId()}.wav",
        format="wav",
        duration=10.0,
    )
    await clip.insert()
    token = create_access_token(
        user_id=str(user.id), email=user.email, subscription_tier=user.subscription_tier, settings=remote_settings
    )
    transport = httpx.ASGITransport(app=create_app(remote_settings))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        resp = await ac.post(f"{API_V1_PREFIX}/clips/{clip.id}/{path}", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 202, resp.text
    job = await Job.get(PydanticObjectId(resp.json()["job_id"]))
    assert job.compute_target == "remote"
    after = await User.get(user.id)
    assert after.credits_balance == user.credits_balance - cost


# ---------------------------------------------------------------------------
# The DAW pack: built from stems and MIDI, so it goes to the worker when both are switched on there
# ---------------------------------------------------------------------------


async def _post_daw(settings, user, clip):
    import httpx

    token = create_access_token(
        user_id=str(user.id), email=user.email, subscription_tier=user.subscription_tier, settings=settings
    )
    transport = httpx.ASGITransport(app=create_app(settings))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
        return await ac.post(
            f"{API_V1_PREFIX}/clips/{clip.id}/export/daw", headers={"Authorization": f"Bearer {token}"}
        )


async def _pro_clip(email):
    user = await make_user(email, tier=PRO)
    workspace = Workspace(name="WS", user_id=user.id)
    await workspace.insert()
    clip = Clip(
        user_id=user.id,
        workspace_id=workspace.id,
        file_path=f"{user.id}/{workspace.id}/clips/{PydanticObjectId()}.wav",
        format="wav",
        duration=10.0,
    )
    await clip.insert()
    return user, clip


@pytest.mark.integration
class TestDawPackRouting:
    async def test_switched_on_it_goes_to_the_worker(self, remote_settings, real_checks):
        user, clip = await _pro_clip("daw-remote@example.com")
        resp = await _post_daw(remote_settings, user, clip)
        assert resp.status_code == 202, resp.text
        job = await Job.get(PydanticObjectId(resp.json()["job_id"]))
        assert job.compute_target == "remote"
        assert (await User.get(user.id)).credits_balance == user.credits_balance - credits_service.DAW_EXPORT_COST

    async def test_with_only_stems_switched_on_a_song_needing_midi_is_refused_free(self, remote_settings, real_checks):
        settings = remote_settings.model_copy(update={"extraction_modes": "stems"})
        user, clip = await _pro_clip("daw-half@example.com")
        resp = await _post_daw(settings, user, clip)
        assert resp.status_code == 503, resp.text
        assert resp.json()["detail"] == availability.DAW_EXPORT_COMING_SOON_DETAIL
        assert (await User.get(user.id)).credits_balance == user.credits_balance
        assert await Job.find(Job.user_id == user.id).count() == 0

    async def test_with_midi_bought_only_stems_need_switching_on(self, remote_settings, real_checks):
        settings = remote_settings.model_copy(update={"extraction_modes": "stems"})
        user, clip = await _pro_clip("daw-midi-had@example.com")
        clip.midi_paths = {label: f"{clip.file_path}.{label}.mid" for label in MIDI}
        await clip.save()
        resp = await _post_daw(settings, user, clip)
        assert resp.status_code == 202, resp.text
        assert (await Job.get(PydanticObjectId(resp.json()["job_id"]))).compute_target == "remote"

    async def test_switched_off_it_stays_refused(self, remote_settings, real_checks):
        settings = remote_settings.model_copy(update={"extraction_modes": ""})
        user, clip = await _pro_clip("daw-off@example.com")
        resp = await _post_daw(settings, user, clip)
        assert resp.status_code == 503, resp.text

    async def test_a_song_with_everything_stays_here_for_free(self, remote_settings, real_checks):
        user, clip = await _pro_clip("daw-all-had@example.com")
        for label in STEMS:
            await Clip(
                user_id=user.id,
                workspace_id=clip.workspace_id,
                file_path=f"{clip.file_path}.{label}.wav",
                format="wav",
                title=label,
                generation_mode="stems",
                parent_clip_ids=[clip.id],
            ).insert()
        clip.midi_paths = {label: f"{clip.file_path}.{label}.mid" for label in MIDI}
        await clip.save()
        resp = await _post_daw(remote_settings, user, clip)
        assert resp.status_code == 202, resp.text
        assert (await Job.get(PydanticObjectId(resp.json()["job_id"]))).compute_target is None
        assert (await User.get(user.id)).credits_balance == user.credits_balance


class TestDawPackOnTheWorker:
    def test_the_daw_pack_is_registered_with_the_extraction_wrapper(self):
        processor = _processor(_RunPod(), _Stager())
        assert processor._handlers["daw_export"].func == processor._run_extraction_handler

    async def test_the_handler_passes_the_worker_to_stems_and_midi(self, monkeypatch):
        from acemusic.api.tasks import daw_export as daw_tasks

        seen = []

        class _Stop(Exception):
            pass

        async def fake_stems(job, storage, remote=None):
            seen.append(("stems", remote))
            made.update({label: object() for label in STEMS})

        async def fake_midi(job, storage, remote=None):
            seen.append(("midi", remote))
            raise _Stop

        made = {}

        async def no_stems(_):
            return dict(made)

        source = Clip.model_construct(id=PydanticObjectId(), midi_paths=None)

        async def load(job):
            return source

        monkeypatch.setattr(daw_tasks, "load_source_clip", load)
        monkeypatch.setattr(daw_tasks, "stem_children", no_stems)
        monkeypatch.setattr(daw_tasks, "process_stems_job", fake_stems)
        monkeypatch.setattr(daw_tasks, "process_midi_job", fake_midi)
        kept = []

        async def keep(job, credits):
            kept.append(credits)

        monkeypatch.setattr(daw_tasks, "keep_delivered", keep)
        remote = object()
        with pytest.raises(_Stop):
            await daw_tasks.process_daw_export_job(_job(job_type="daw_export"), "storage", remote=remote)
        assert seen == [("stems", remote), ("midi", remote)]
        assert kept == [credits_service.STEMS_COST]  # the stems landed; the MIDI did not


@pytest.mark.integration
async def test_a_pack_that_fails_after_its_stems_refunds_only_the_rest(remote_settings, real_checks, storage):
    from acemusic.api.models import JobStatus
    from acemusic.api.tasks import daw_export as daw_tasks

    user, clip = await _pro_clip("daw-partial-refund@example.com")
    storage.upload(clip.file_path, b"RIFF song")
    resp = await _post_daw(remote_settings, user, clip)
    assert resp.status_code == 202, resp.text
    job = await Job.get(PydanticObjectId(resp.json()["job_id"]))

    # The worker makes the stems, then returns no MIDI.
    with pytest.raises(JobProcessingError):
        await daw_tasks.process_daw_export_job(job, storage, remote=_FakeRemote(STEMS))
    await job.set({Job.status: JobStatus.FAILED})
    await credits_service.refund_failed_job(job)

    assert len(await _stem_children(clip)) == 4  # the song keeps its stems...
    after = await User.get(user.id)
    assert after.credits_balance == user.credits_balance - credits_service.STEMS_COST  # ...for what they cost alone
    # and, the stems now bought, a pack later costs only the MIDI's share.
    assert credits_service.daw_pack_cost(has_stems=True, has_midi=False) == credits_service.MIDI_COST


@pytest.mark.integration
async def test_an_incomplete_local_midi_set_keeps_nothing(mongo_db, storage, monkeypatch):
    """Here (no worker) a part with no notes can be left out: that MIDI isn't bought, so a failed pack keeps nothing."""
    from acemusic.api.tasks import daw_export as daw_tasks

    clip, job = await _song(storage, "daw-local-partial-midi@example.com")
    for label in STEMS:
        child = Clip(
            user_id=clip.user_id,
            workspace_id=clip.workspace_id,
            file_path=f"{clip.user_id}/{clip.workspace_id}/clips/{PydanticObjectId()}.wav",
            title=label,
            format="wav",
            parent_clip_ids=[clip.id],
            generation_mode="stems",
        )
        storage.upload(child.file_path, b"stem")
        await child.insert()

    async def partial_midi(job, storage, remote=None):
        source = await Clip.get(clip.id)
        await source.set({Clip.midi_paths: {"drums": "x.mid", "bass": "y.mid"}})

    kept = []

    async def keep(job, credits):
        kept.append(credits)

    monkeypatch.setattr(daw_tasks, "process_midi_job", partial_midi)
    monkeypatch.setattr(daw_tasks, "keep_delivered", keep)
    with pytest.raises(Exception):
        await daw_tasks.process_daw_export_job(job, storage)
    assert kept == []
