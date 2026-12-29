"""RunPod turning work away (an empty balance, no GPUs): the job fails as temporarily unavailable and is refunded.

Two shapes: RunPod refuses ``/run`` outright, or it accepts the job and leaves it IN_QUEUE because no worker can
start. The client tests mock ``httpx`` as ``test_runpod_client`` does; the processor tests run the real processor
against a real local MongoDB with an in-process RunPod double, as ``test_job_processor`` does.
"""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from acemusic.api.models import Job, JobStatus
from acemusic.api.tasks import processor as processor_module
from acemusic.api.tasks.common import COMPUTE_UNAVAILABLE_MESSAGE
from acemusic.api.tasks.processor import JobProcessor
from acemusic.runpod_client import RunPodClient, RunPodError
from acemusic.storage import LocalStorage
from tests.test_job_processor import _enqueue, _ExplodingClient, _FakeRunPodClient, _is_status, _wait_until
from tests.test_runpod_client import _client, _err, _ok

# ---------------------------------------------------------------------------
# The client: what the processor needs to tell the shapes apart
# ---------------------------------------------------------------------------


class TestClientSignals:
    def test_a_refused_submit_keeps_its_http_status(self) -> None:
        with patch("acemusic.runpod_client.httpx.post", return_value=_err(402, text="insufficient balance")):
            with pytest.raises(RunPodError) as raised:
                _client().submit({"prompt": "x"})
        assert raised.value.status_code == 402

    def test_a_transport_failure_has_no_status(self) -> None:
        import httpx

        with patch("acemusic.runpod_client.httpx.post", side_effect=httpx.ConnectError("refused")):
            with pytest.raises(RunPodError) as raised:
                _client().submit({"prompt": "x"})
        assert raised.value.status_code is None

    @pytest.mark.parametrize(("raw", "queued"), [("IN_QUEUE", True), ("IN_PROGRESS", False)])
    def test_status_says_whether_the_job_is_still_queued(self, raw: str, queued: bool) -> None:
        with patch("acemusic.runpod_client.httpx.get", return_value=_ok({"status": raw})):
            result = _client().query_result("job-1")
        assert result["status"] == "pending"
        assert result["queued"] is queued

    @pytest.mark.parametrize(
        ("workers", "live"),
        [
            ({"idle": 0, "initializing": 0, "ready": 0, "running": 0, "throttled": 2, "unhealthy": 0}, 0),
            ({}, 0),
            ({"initializing": 1, "throttled": 1}, 1),
            ({"idle": 1, "running": 2}, 3),
        ],
    )
    def test_live_workers_counts_only_workers_up_or_starting(self, workers: dict, live: int) -> None:
        body = {"jobs": {"inQueue": 1}, "workers": workers}
        with patch("acemusic.runpod_client.httpx.get", return_value=_ok(body)):
            assert _client().live_workers() == live

    def test_live_workers_is_unknown_when_health_cannot_be_read(self) -> None:
        with patch("acemusic.runpod_client.httpx.get", return_value=_err(500)):
            assert RunPodClient(endpoint_id="ep", api_key="k").live_workers() is None


# ---------------------------------------------------------------------------
# The processor: the job fails, is refunded, and says so plainly
# ---------------------------------------------------------------------------


class _RefusingRunPod(_FakeRunPodClient):
    def __init__(self, error: RunPodError) -> None:
        super().__init__()
        self._refusal = error

    def submit_task(self, **kwargs) -> str:
        self.submitted.append(kwargs)
        raise self._refusal


class _QueuedRunPod(_FakeRunPodClient):
    """Accepts the job and leaves it IN_QUEUE; ``/health`` answers from ``live`` in turn (the last one repeats)."""

    def __init__(self, live: list[int | None]) -> None:
        super().__init__()
        self._live = list(live)
        self.health_checks = 0

    def query_result(self, task_id: str, timeout: float = 10.0) -> dict:
        return {"status": "pending", "audio_urls": [], "error": None, "queued": True}

    def live_workers(self, timeout: float = 5.0) -> int | None:
        self.health_checks += 1
        return self._live.pop(0) if len(self._live) > 1 else self._live[0]


@pytest.fixture
def refunds(monkeypatch) -> list:
    """The jobs the processor asked to refund (the refund itself is covered by the credits tests)."""
    asked: list = []

    async def refund(job):
        asked.append(job.id)

    monkeypatch.setattr(processor_module.credits_service, "refund_failed_job", refund)
    return asked


def _processor(tmp_path, runpod, **queue) -> JobProcessor:
    settings = {
        "runpod_queue_timeout": 30.0,
        "runpod_queue_grace": 0.1,
        "runpod_queue_check_interval": 0.04,
        **queue,
    }
    return JobProcessor(
        concurrency=1,
        poll_interval=0.01,
        poll_timeout=5.0,
        ace_poll_interval=0.01,
        client_factory=lambda: _ExplodingClient(),
        runpod_client_factory=lambda: runpod,
        runpod_poll_interval=0.01,
        runpod_timeout=30.0,
        storage_factory=lambda: LocalStorage(root_dir=tmp_path),
        **settings,
    )


async def _run_until_failed(proc: JobProcessor, job: Job, timeout: float = 5.0) -> Job:
    await proc.start()
    try:
        assert await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED), timeout=timeout)
    finally:
        await proc.stop()
    return await Job.get(job.id)


def test_the_message_says_the_credits_were_refunded() -> None:
    # The job was charged when it was made and refunded when it failed, so "not charged" would be untrue.
    assert COMPUTE_UNAVAILABLE_MESSAGE == (
        "Song making is temporarily unavailable. Your credits have been refunded. Try again later."
    )


class TestSubmitRefused:
    @pytest.mark.parametrize("status", [401, 402, 403, 429, 500, 503])
    async def test_a_refusal_fails_as_unavailable_and_refunds(self, mongo_db, tmp_path, refunds, status) -> None:
        runpod = _RefusingRunPod(RunPodError(f"RunPod submit failed: {status}", status_code=status))
        job = await _enqueue(compute_target="remote")
        failed = await _run_until_failed(_processor(tmp_path, runpod), job)
        assert failed.error == COMPUTE_UNAVAILABLE_MESSAGE
        assert refunds == [job.id]

    @pytest.mark.parametrize("status", [400, 422])
    async def test_a_bad_request_keeps_the_generic_message_and_logs_loudly(
        self, mongo_db, tmp_path, refunds, caplog, status
    ) -> None:
        runpod = _RefusingRunPod(RunPodError(f"RunPod submit failed: {status}", status_code=status))
        job = await _enqueue(compute_target="remote")
        with caplog.at_level(logging.ERROR, logger="acemusic.api.tasks.processor"):
            failed = await _run_until_failed(_processor(tmp_path, runpod), job)
        assert failed.error.startswith("This track didn't finish. Any credits it used were refunded.")
        assert refunds == [job.id]
        assert any("bad request" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)

    async def test_a_connection_failure_keeps_the_busy_message(self, mongo_db, tmp_path, refunds) -> None:
        # As RunPodClient raises it: chained to the httpx error, which is what marks the failure as busy.
        runpod = _RefusingRunPod(_connection_error())
        job = await _enqueue(compute_target="remote")
        failed = await _run_until_failed(_processor(tmp_path, runpod), job)
        assert failed.error.startswith("The music server is busy right now.")
        assert refunds == [job.id]


class TestNoWorkerCanStart:
    async def test_three_checks_with_no_live_worker_over_the_grace_fail_and_refund(
        self, mongo_db, tmp_path, refunds
    ) -> None:
        runpod = _QueuedRunPod(live=[0])
        job = await _enqueue(compute_target="remote")
        failed = await _run_until_failed(_processor(tmp_path, runpod), job)
        assert failed.error == COMPUTE_UNAVAILABLE_MESSAGE
        assert refunds == [job.id]
        assert runpod.cancelled == ["runpod-job-1"]  # never left to start later
        assert runpod.health_checks >= 3

    async def test_checks_must_span_the_grace_not_just_number_three(self, mongo_db, tmp_path, refunds) -> None:
        # Three quick checks inside the grace aren't enough: throttling can clear in minutes.
        runpod = _QueuedRunPod(live=[0])
        job = await _enqueue(compute_target="remote")
        proc = _processor(tmp_path, runpod, runpod_queue_grace=0.5, runpod_queue_check_interval=0.02)
        await proc.start()
        try:
            assert await _wait_until(lambda: _checks(runpod, 3), timeout=2)
            assert (await Job.get(job.id)).status == JobStatus.PROCESSING
            assert await _wait_until(lambda: _is_status(job.id, JobStatus.FAILED), timeout=5)
        finally:
            await proc.stop()
        assert runpod.health_checks > 3

    async def test_a_starting_worker_keeps_a_cold_start_waiting(self, mongo_db, tmp_path, refunds) -> None:
        # Two empty checks, then a worker initializing: the run of empty checks ends, so the job keeps waiting.
        runpod = _QueuedRunPod(live=[0, 0, 1])
        job = await _enqueue(compute_target="remote")
        proc = _processor(tmp_path, runpod)
        await proc.start()
        try:
            assert await _wait_until(lambda: _checks(runpod, 8), timeout=3)
            assert (await Job.get(job.id)).status == JobStatus.PROCESSING
        finally:
            await proc.stop()
        assert refunds == []

    async def test_unreadable_health_never_fails_a_job_by_itself(self, mongo_db, tmp_path, refunds) -> None:
        runpod = _QueuedRunPod(live=[0, 0, None, 0, 0, None])
        runpod._live.append(None)
        job = await _enqueue(compute_target="remote")
        proc = _processor(tmp_path, runpod)
        await proc.start()
        try:
            assert await _wait_until(lambda: _checks(runpod, 8), timeout=3)
            assert (await Job.get(job.id)).status == JobStatus.PROCESSING
        finally:
            await proc.stop()

    async def test_a_job_queued_past_the_queue_timeout_fails_whatever_health_says(
        self, mongo_db, tmp_path, refunds
    ) -> None:
        runpod = _QueuedRunPod(live=[1])  # health keeps saying a worker is starting, and none ever takes the job
        job = await _enqueue(compute_target="remote")
        failed = await _run_until_failed(_processor(tmp_path, runpod, runpod_queue_timeout=0.3), job)
        assert failed.error == COMPUTE_UNAVAILABLE_MESSAGE
        assert refunds == [job.id]
        assert runpod.cancelled == ["runpod-job-1"]


async def _checks(runpod: _QueuedRunPod, count: int) -> bool:
    return runpod.health_checks >= count


def _connection_error() -> RunPodError:
    """A RunPodError chained to its httpx cause, exactly as ``RunPodClient.submit`` raises it."""
    import httpx

    try:
        try:
            raise httpx.ConnectError("connection refused")
        except httpx.ConnectError as exc:
            raise RunPodError("RunPod submit failed: connection refused", is_connection=True) from exc
    except RunPodError as error:
        return error
