"""Editing jobs on RunPod: the source song is staged in the worker's bucket and removed however the job ends.

Runs without services: the processor's iterative adapter is called directly with a stand-in RunPod client, a stand-in
stager and a stand-in iterative handler that submits and polls the way ``tasks/iterative.py`` does.
"""

import asyncio

import pytest
from beanie import PydanticObjectId

from acemusic.api.models import Job
from acemusic.api.routers import iterative as iterative_router
from acemusic.api.services import source_staging
from acemusic.api.services.routing import ComputeTarget
from acemusic.api.services.source_staging import SourceStager, StagingError
from acemusic.api.settings import ApiSettings
from acemusic.api.tasks.common import JobProcessingError
from acemusic.api.tasks.processor import JobProcessor, RemoteEditClient

# ---------------------------------------------------------------------------
# Stand-ins
# ---------------------------------------------------------------------------


class _RunPod:
    def __init__(self, statuses=("completed",)):
        self.statuses = list(statuses)
        self.submitted: list[dict] = []
        self.cancelled: list[str] = []

    def submit_task(self, **kwargs):
        self.submitted.append(kwargs)
        return f"rp-{len(self.submitted)}"

    def query_result(self, task_id):
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {"status": status, "audio_urls": ["https://bucket.example/out.mp3"] if status == "completed" else []}

    def download_audio(self, url):
        return b"AUDIO"

    def cancel(self, task_id):
        self.cancelled.append(task_id)


class _Stager:
    def __init__(self, fail=False):
        self.fail = fail
        self.staged: list[str] = []
        self.cleaned = 0

    def stage(self, path):
        if self.fail:
            raise StagingError("Couldn't stage the source song for the GPU worker (ClientError)")
        self.staged.append(str(path))
        return f"https://bucket.example/runpod/sources/job/{len(self.staged)}.wav?X-Amz-Signature=s"

    def cleanup(self):
        self.cleaned += 1


async def _editing_handler(job, *, storage, client, poll):
    """Submits with a local source path and polls, as tasks/iterative.py's _submit_and_download does."""
    task_id = await asyncio.to_thread(lambda: client.submit_task(task_type="repaint", src_audio_path="/tmp/src.wav"))
    result = await poll(client, task_id)
    if result.get("status") == "failed":
        raise JobProcessingError("ACE-Step task failed")
    return {"clip_ids": ["c1"]}


def _processor(runpod, stager, *, timeout=5.0):
    return JobProcessor(
        concurrency=0,
        client_factory=lambda: pytest.fail("a remote editing job must not use the local engine"),
        runpod_client_factory=lambda: runpod,
        source_stager_factory=lambda job_id: stager,
        runpod_poll_interval=0.01,
        runpod_timeout=timeout,
        storage_factory=lambda: None,
    )


def _job(target="remote"):
    return Job.model_construct(id=PydanticObjectId(), job_type="repaint", compute_target=target, input_params={})


# ---------------------------------------------------------------------------
# The source is removed on every path
# ---------------------------------------------------------------------------


class TestSourceRemovedHoweverTheJobEnds:
    async def test_completed(self) -> None:
        runpod, stager = _RunPod(), _Stager()
        out = await _processor(runpod, stager)._run_iterative_handler(_editing_handler, _job())
        assert out == {"clip_ids": ["c1"]}
        assert stager.cleaned == 1
        assert runpod.cancelled == []
        # The worker got a link, never this host's path.
        assert "src_audio_path" not in runpod.submitted[0]
        assert runpod.submitted[0]["src_audio_url"].startswith("https://")

    async def test_failed_at_runpod(self) -> None:
        runpod, stager = _RunPod(statuses=("failed",)), _Stager()
        with pytest.raises(JobProcessingError):
            await _processor(runpod, stager)._run_iterative_handler(_editing_handler, _job())
        assert stager.cleaned == 1
        assert runpod.cancelled == []  # it ended at RunPod: nothing to cancel

    async def test_timed_out(self) -> None:
        runpod, stager = _RunPod(statuses=("in_progress",)), _Stager()
        with pytest.raises(JobProcessingError, match="Timed out"):
            await _processor(runpod, stager, timeout=0.05)._run_iterative_handler(_editing_handler, _job())
        assert stager.cleaned == 1
        assert runpod.cancelled == ["rp-1"]  # given up on, so cancelled at RunPod

    async def test_cancelled_by_a_shutdown(self) -> None:
        runpod, stager = _RunPod(statuses=("in_progress",)), _Stager()
        task = asyncio.ensure_future(
            _processor(runpod, stager, timeout=60)._run_iterative_handler(_editing_handler, _job())
        )
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stager.cleaned == 1
        assert runpod.cancelled == ["rp-1"]

    async def test_staging_itself_failed(self) -> None:
        runpod, stager = _RunPod(), _Stager(fail=True)
        with pytest.raises(StagingError):
            await _processor(runpod, stager)._run_iterative_handler(_editing_handler, _job())
        assert stager.cleaned == 1
        assert runpod.submitted == []

    async def test_a_job_the_sweeper_requeues_is_staged_afresh_and_cleaned_each_run(self) -> None:
        # The sweeper never marks a job failed: it re-queues a stale one, and the next run starts over.
        runpod = _RunPod(statuses=("in_progress",))
        first, second = _Stager(), _Stager()
        stagers = iter([first, second])
        proc = _processor(runpod, None, timeout=60)
        proc._source_stager_factory = lambda job_id: next(stagers)
        job = _job()
        task = asyncio.ensure_future(proc._run_iterative_handler(_editing_handler, job))
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        runpod.statuses = ["completed"]
        await proc._run_iterative_handler(_editing_handler, job)
        assert (first.cleaned, second.cleaned) == (1, 1)
        assert len(first.staged) == len(second.staged) == 1


class TestRemoteSetup:
    async def test_a_local_job_is_unchanged(self) -> None:
        calls = []

        async def handler(job, *, storage, client, poll):
            calls.append(client)
            return {}

        local = object()
        proc = JobProcessor(concurrency=0, client_factory=lambda: local, storage_factory=lambda: None)
        await proc._run_iterative_handler(handler, _job(target="local"))
        assert calls == [local]

    async def test_remote_without_staging_fails_clearly(self) -> None:
        proc = JobProcessor(
            concurrency=0, client_factory=lambda: None, runpod_client_factory=_RunPod, storage_factory=lambda: None
        )
        with pytest.raises(JobProcessingError, match="source staging is not configured"):
            await proc._run_iterative_handler(_editing_handler, _job())

    def test_a_mashup_reference_becomes_a_reference_link(self) -> None:
        runpod, stager = _RunPod(), _Stager()
        RemoteEditClient(runpod, stager).submit_task(src_audio_path="/a.wav", ref_audio_path="/b.wav")
        sent = runpod.submitted[0]
        assert set(sent) == {"src_audio_url", "reference_audio_url"}
        assert stager.staged == ["/a.wav", "/b.wav"]

    def test_sets_no_voice(self) -> None:
        assert RemoteEditClient(_RunPod(), _Stager()).base_url is None


# ---------------------------------------------------------------------------
# The stager
# ---------------------------------------------------------------------------


class _S3:
    def __init__(self, fail_put=False, fail_delete=False):
        self.fail_put, self.fail_delete = fail_put, fail_delete
        self.put: list[str] = []
        self.deleted: list[str] = []
        self.expiry = None

    def put_object(self, Bucket, Key, Body):
        if self.fail_put:
            raise RuntimeError("AccessDenied for https://x?X-Amz-Signature=secret")
        self.put.append(Key)

    def generate_presigned_url(self, op, Params, ExpiresIn):
        self.expiry = ExpiresIn
        return f"https://bucket.example/{Params['Key']}?X-Amz-Signature=s"

    def delete_object(self, Bucket, Key):
        if self.fail_delete:
            raise RuntimeError("down")
        self.deleted.append(Key)


class TestSourceStager:
    def test_stages_under_runpod_sources_with_an_hour_link(self, tmp_path) -> None:
        src = tmp_path / "song.mp3"
        src.write_bytes(b"x")
        s3 = _S3()
        stager = SourceStager(s3, "ams-runpod-audio", "job123")
        link = stager.stage(src)
        assert s3.put[0].startswith("runpod/sources/job123/") and s3.put[0].endswith(".mp3")
        assert s3.expiry == source_staging.LINK_SECONDS == 3600
        assert link.startswith("https://")
        stager.cleanup()
        assert s3.deleted == s3.put
        assert stager.keys == []

    def test_an_upload_failure_names_no_link_or_key(self, tmp_path) -> None:
        src = tmp_path / "song.wav"
        src.write_bytes(b"x")
        with pytest.raises(StagingError) as exc:
            SourceStager(_S3(fail_put=True), "b", "j").stage(src)
        assert "secret" not in str(exc.value)

    def test_cleanup_never_raises(self, tmp_path) -> None:
        src = tmp_path / "song.wav"
        src.write_bytes(b"x")
        stager = SourceStager(_S3(fail_delete=True), "b", "j")
        stager.stage(src)
        stager.cleanup()  # logged; the bucket's 1-day expiry removes it


# ---------------------------------------------------------------------------
# Routing, before charging
# ---------------------------------------------------------------------------


def _settings(**staging) -> ApiSettings:
    return ApiSettings(jwt_secret_key="x" * 32, **staging)


STAGING = {
    "staging_bucket": "ams-runpod-audio",
    "staging_endpoint_url": "https://acct.r2.cloudflarestorage.com",
    "staging_access_key_id": "id",
    "staging_secret_access_key": "secret",
}


class TestRouting:
    @pytest.fixture
    def asked(self, monkeypatch):
        seen = {}

        async def resolve(**kwargs):
            seen.update(kwargs)
            return ComputeTarget.REMOTE

        monkeypatch.setattr(iterative_router.routing_service, "resolve_compute_target", resolve)
        return seen

    def test_staging_needs_all_four_settings(self) -> None:
        assert _settings(**STAGING).staging_enabled
        assert not _settings(**{**STAGING, "staging_secret_access_key": None}).staging_enabled

    async def test_without_staging_an_edit_is_pinned_local(self, asked) -> None:
        await iterative_router._resolve_edit_target(_settings(), voice=False)
        assert asked["request_target"] == "local"

    async def test_with_staging_the_preference_decides(self, asked) -> None:
        assert await iterative_router._resolve_edit_target(_settings(**STAGING), voice=False) == ComputeTarget.REMOTE
        assert asked["request_target"] is None

    async def test_a_custom_voice_stays_local(self, asked) -> None:
        await iterative_router._resolve_edit_target(_settings(**STAGING), voice=True)
        assert asked["request_target"] == "local"


class TestLinkHost:
    def test_links_are_path_style_on_the_endpoint_host(self, monkeypatch) -> None:
        # The worker fetches only from the endpoint's own host, so the bucket must not move into the hostname.
        import sys
        import types

        made = {}
        boto3 = types.SimpleNamespace(
            client=lambda service, **kwargs: made.update(service=service, **kwargs) or object()
        )
        config_mod = types.ModuleType("botocore.config")
        config_mod.Config = lambda **kwargs: kwargs
        monkeypatch.setitem(sys.modules, "boto3", boto3)
        monkeypatch.setitem(sys.modules, "botocore", types.ModuleType("botocore"))
        monkeypatch.setitem(sys.modules, "botocore.config", config_mod)

        SourceStager.from_settings(_settings(**STAGING), "job1")
        assert made["config"] == {"s3": {"addressing_style": "path"}}
        assert made["endpoint_url"] == STAGING["staging_endpoint_url"]
        assert made["region_name"] == "auto"


# ---------------------------------------------------------------------------
# A shutdown while a submit is still in flight
# ---------------------------------------------------------------------------


class _SlowRunPod(_RunPod):
    """A submit that blocks until released, as a slow RunPod answer would hold the worker thread."""

    def __init__(self):
        super().__init__(statuses=("in_progress",))
        import threading

        self.release = threading.Event()
        self.returned = threading.Event()

    def submit_task(self, **kwargs):
        self.release.wait(5)
        task_id = super().submit_task(**kwargs)
        self.returned.set()
        return task_id


class TestShutdownDuringSubmit:
    async def test_the_cleanup_waits_for_the_submit_and_cancels_its_task(self) -> None:
        runpod, stager = _SlowRunPod(), _Stager()
        task = asyncio.ensure_future(
            _processor(runpod, stager, timeout=60)._run_iterative_handler(_editing_handler, _job())
        )
        await asyncio.sleep(0.1)  # the submit is in flight in its thread
        task.cancel()
        asyncio.get_running_loop().call_later(0.2, runpod.release.set)
        with pytest.raises(asyncio.CancelledError):
            await task
        # The task RunPod accepted is cancelled once, and its source removed: by the submit itself, which answered after
        # the job stopped, and again by the job's clean-up (removing is idempotent).
        assert runpod.cancelled == ["rp-1"]
        assert stager.cleaned == 2

    async def test_a_submit_that_outlasts_the_grace_cancels_its_own_task(self, monkeypatch) -> None:
        from acemusic.api.tasks import processor as processor_module

        monkeypatch.setattr(processor_module, "_SUBMIT_GRACE_SECONDS", 0.05)
        runpod, stager = _SlowRunPod(), _Stager()
        task = asyncio.ensure_future(
            _processor(runpod, stager, timeout=60)._run_iterative_handler(_editing_handler, _job())
        )
        await asyncio.sleep(0.1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert runpod.cancelled == []  # not answered yet when the job gave up
        runpod.release.set()
        await asyncio.to_thread(runpod.returned.wait, 5)
        await asyncio.sleep(0.05)
        assert runpod.cancelled == ["rp-1"]
        # The job's clean-up ran before this upload was recorded; the late submit removes it itself.
        assert stager.cleaned == 2

    def test_no_new_submit_after_close(self) -> None:
        client = RemoteEditClient(_RunPod(), _Stager())
        assert client.close(0.1) is True
        with pytest.raises(JobProcessingError):
            client.submit_task(src_audio_path="/a.wav")


# ---------------------------------------------------------------------------
# The plan rule for a Pro-only primary model
# ---------------------------------------------------------------------------


class TestModelTier:
    @pytest.fixture
    def checked(self, monkeypatch):
        calls = []

        async def require(user_id, capability):
            calls.append((user_id, capability))

        monkeypatch.setattr(iterative_router, "require_tier_capability", require)
        return calls

    async def test_an_xl_primary_on_runpod_needs_the_pro_capability(self, checked) -> None:
        from acemusic.api.services.tiers import Capability

        settings = _settings(runpod_models="xl-turbo")
        await iterative_router._require_model_tier(settings, ComputeTarget.REMOTE, "u1")
        assert checked == [("u1", Capability.XL_MODELS)]

    async def test_turbo_or_a_local_edit_needs_nothing_more(self, checked) -> None:
        await iterative_router._require_model_tier(_settings(), ComputeTarget.REMOTE, "u1")
        await iterative_router._require_model_tier(_settings(runpod_models="xl-turbo"), ComputeTarget.LOCAL, "u1")
        assert checked == []


# ---------------------------------------------------------------------------
# RunPod turning an edit away (an empty balance, no GPUs)
# ---------------------------------------------------------------------------


class TestRunPodTurnsTheEditAway:
    async def test_a_refused_submit_fails_as_unavailable_and_removes_the_source(self) -> None:
        from acemusic.api.tasks.common import COMPUTE_UNAVAILABLE_MESSAGE, ComputeRefusedError
        from acemusic.runpod_client import RunPodError

        class _Refusing(_RunPod):
            def submit_task(self, **kwargs):
                raise RunPodError("RunPod submit failed: 402", status_code=402)

        stager = _Stager()
        with pytest.raises(ComputeRefusedError) as raised:
            await _processor(_Refusing(), stager)._run_iterative_handler(_editing_handler, _job())
        assert str(raised.value) == COMPUTE_UNAVAILABLE_MESSAGE
        assert stager.cleaned == 1

    async def test_a_queue_no_worker_can_take_fails_as_unavailable_cancels_and_removes_the_source(self) -> None:
        from acemusic.api.tasks.common import ComputeRefusedError

        class _Stuck(_RunPod):
            def query_result(self, task_id):
                return {"status": "pending", "audio_urls": [], "error": None, "queued": True}

            def live_workers(self):
                return 0

        runpod, stager = _Stuck(), _Stager()
        proc = JobProcessor(
            concurrency=0,
            client_factory=lambda: pytest.fail("a remote editing job must not use the local engine"),
            runpod_client_factory=lambda: runpod,
            source_stager_factory=lambda job_id: stager,
            runpod_poll_interval=0.01,
            runpod_timeout=5.0,
            runpod_queue_grace=0.05,
            runpod_queue_check_interval=0.02,
            storage_factory=lambda: None,
        )
        with pytest.raises(ComputeRefusedError):
            await proc._run_iterative_handler(_editing_handler, _job())
        assert runpod.cancelled == ["rp-1"]
        assert stager.cleaned == 1

    async def test_a_connection_failure_on_an_edit_keeps_its_network_cause(self) -> None:
        import httpx

        from acemusic.api.tasks.common import failure_message
        from acemusic.runpod_client import RunPodError

        class _Unreachable(_RunPod):
            def submit_task(self, **kwargs):
                try:
                    raise httpx.ConnectError("connection refused")
                except httpx.ConnectError as exc:
                    raise RunPodError("RunPod submit failed: connection refused", is_connection=True) from exc

        with pytest.raises(RunPodError) as raised:
            await _processor(_Unreachable(), _Stager())._run_iterative_handler(_editing_handler, _job())
        assert isinstance(raised.value.__cause__, httpx.ConnectError)
        assert failure_message("generation", raised.value).startswith("The music server is busy right now.")
