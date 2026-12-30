"""HTTP client for RunPod serverless endpoints (US-11.2).

Drives remote GPU generation on a RunPod serverless endpoint running the ACE-Step
worker image (US-11.3). The endpoint's API contract:

- POST ``/run``                 → submit a job; response ``{"id": ..., "status": ...}``
- GET  ``/status/{job_id}``     → poll job status; ``{"status": "IN_QUEUE" | "IN_PROGRESS"
                                   | "COMPLETED" | "FAILED" | ..., "output": ..., "error": ...}``
- GET  ``/health``              → endpoint readiness (used by the routing engine)

The client deliberately mirrors :class:`acemusic.client.AceStepClient`'s *consumer*
interface (``submit_task`` / ``query_result`` / ``download_audio``) and its normalised
``query_result`` return shape so the job processor's existing poll-and-store helpers
work against either backend unchanged. Status values are normalised to the same
``"pending" | "completed" | "failed"`` vocabulary the processor already understands.

Transient server errors (HTTP 5xx) are retried inside the client with exponential
backoff so the processor stays unaware of retry mechanics. 4xx errors fail fast.
"""

from __future__ import annotations

import logging
import urllib.parse
from typing import Any

import httpx

from acemusic import _http
from acemusic.constants import ace_step_model_name
from acemusic.engine_request import release_task_fields

logger = logging.getLogger(__name__)

# Hosts that resolve on the worker (or the platform host) rather than across the
# network. A correctly-configured worker (US-11.x) uploads clips to S3 and never emits
# these, but a stale worker image might — so they are dropped here as a safety net so
# the platform never tries to fetch audio it cannot reach.
_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})

# RunPod serverless states normalised onto the processor's status vocabulary. Any
# unknown state is treated as still-pending so the poll loop keeps waiting (and is
# eventually capped by the caller's timeout) rather than failing on a new state.
_STATUS_MAP = {
    "in_queue": "pending",
    "in_progress": "pending",
    "completed": "completed",
    "failed": "failed",
    "cancelled": "failed",
    "timed_out": "failed",
}

DEFAULT_BASE_URL = "https://api.runpod.ai/v2"

#: The ``/health`` worker states that mean a worker is up or on its way. Throttled (no GPU to be had) and unhealthy
#: workers aren't counted.
LIVE_WORKER_STATES = ("idle", "initializing", "ready", "running")


class RunPodError(Exception):
    """Raised when the RunPod API returns an error or is unreachable.

    Two flags classify transport failures (mirroring :class:`AceStepError`) so a
    caller can tell them from an API/HTTP-status error without sniffing message
    text:

    - ``is_connection`` is True for any transport-level failure (connection
      refused, DNS failure, timeout) — the request never got an HTTP response.
      HTTP-status errors leave it False.
    - ``is_timeout`` is True only for a *read* timeout: the connection was
      established but the server was slow to respond (e.g. a cold start spinning
      up a serverless worker). Connect timeouts and refused/DNS failures leave
      it False so an unreachable host still fast-fails.

    ``status_code`` is the HTTP status RunPod answered with, for an HTTP-status error; None otherwise.
    """

    def __init__(
        self, message: str, *, is_timeout: bool = False, is_connection: bool = False, status_code: int | None = None
    ) -> None:
        super().__init__(message)
        self.is_timeout = is_timeout
        self.is_connection = is_connection
        self.status_code = status_code


class RunPodClient:
    """Reusable HTTP client for a RunPod serverless endpoint."""

    def __init__(self, endpoint_id: str, api_key: str, base_url: str = DEFAULT_BASE_URL) -> None:
        """Initialise the client for ``endpoint_id`` authenticated with ``api_key``."""
        self.endpoint_id = endpoint_id
        self.base_url = f"{base_url.rstrip('/')}/{endpoint_id}"
        self._headers = {"Authorization": f"Bearer {api_key}"}

    def submit(self, input_params: dict, timeout: float = 30.0) -> str:
        """Submit a job via POST ``/run`` and return the RunPod job id.

        ``input_params`` is wrapped in the serverless ``{"input": ...}`` envelope the
        worker expects.

        Raises:
            RunPodError: on HTTP error, connection failure, timeout, or a
                response missing the job id.
        """
        try:
            response = _http.request(
                httpx.post, f"{self.base_url}/run", headers=self._headers, json={"input": input_params}, timeout=timeout
            )
            response.raise_for_status()
            data = response.json()
            job_id = data.get("id")
            if not job_id:
                raise RunPodError(f"No job id in RunPod response: {data}")
            return job_id
        except httpx.HTTPStatusError as exc:
            raise RunPodError(
                f"RunPod submit failed: {exc.response.status_code} {exc.response.text}",
                status_code=exc.response.status_code,
            ) from exc
        except httpx.RequestError as exc:
            raise RunPodError(
                f"RunPod submit failed: {exc}", is_timeout=isinstance(exc, httpx.ReadTimeout), is_connection=True
            ) from exc

    def submit_task(self, **kwargs: Any) -> str:
        """Alias matching :meth:`AceStepClient.submit_task` so the processor can treat
        both backends uniformly: the keyword generation params become the RunPod input.

        The worker forwards its input to ACE-Step's ``/release_task`` unchanged, so it is put
        in that endpoint's terms here, as :meth:`AceStepClient.submit_task` does for the local
        server: ``audio_format`` (ACE-Step ignores ``format`` and returns mp3, which would be
        stored under a ``.wav`` name), ``batch_size`` (two versions per request) and the
        model's checkpoint directory name.
        """
        return self.submit(release_task_input(kwargs))

    def query_result(self, job_id: str, timeout: float = 10.0) -> dict:
        """Poll GET ``/status/{job_id}`` and return a normalised result dict.

        Returns:
            dict with keys (mirroring :meth:`AceStepClient.query_result`):
              - status: "pending" | "completed" | "failed"
              - audio_urls: list of audio URLs (empty until completed)
              - error: error message string or None
              - files: a stems or MIDI job's files by name, only when the worker sent them
              - delay_ms / execution_ms: RunPod's own timings, only when it sends them

        Transient 5xx responses are retried with backoff before failing.

        Raises:
            RunPodError: on a 4xx, a 5xx that survives the retry budget,
                connection failure, or timeout.
        """
        try:
            response = _http.request(
                httpx.get, f"{self.base_url}/status/{job_id}", headers=self._headers, timeout=timeout
            )
            response.raise_for_status()
            data = response.json()
        except httpx.HTTPStatusError as exc:
            raise RunPodError(
                f"RunPod status failed: {exc.response.status_code} {exc.response.text}",
                status_code=exc.response.status_code,
            ) from exc
        except httpx.RequestError as exc:
            raise RunPodError(
                f"RunPod status failed: {exc}", is_timeout=isinstance(exc, httpx.ReadTimeout), is_connection=True
            ) from exc

        raw_status = str(data.get("status", "")).lower()
        status = _STATUS_MAP.get(raw_status, "pending")
        error = data.get("error")
        audio_urls = _extract_audio_urls(data.get("output")) if status == "completed" else []
        # ``queued``: still waiting for a worker to take it (IN_QUEUE), as against running (IN_PROGRESS). The
        # processor watches a job that stays queued for a sign that no worker can start.
        result: dict = {"status": status, "audio_urls": audio_urls, "error": error, "queued": raw_status == "in_queue"}
        # A stems or MIDI job's files by name ({"vocals": link, ...}, docker/handler.py ``run_extraction``).
        if status == "completed":
            files = _named_files(data.get("output"))
            if files:
                result["files"] = files
        # RunPod's own timings, in milliseconds: delayTime is the wait before a worker took the job (queue and cold
        # start), executionTime the run itself. Passed on when RunPod sends them, for measuring GPU cost per job.
        for source, key in (("delayTime", "delay_ms"), ("executionTime", "execution_ms")):
            value = data.get(source)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value >= 0:
                result[key] = int(value)
        return result

    def cancel(self, job_id: str, timeout: float = 10.0) -> None:
        """Cancel a job via POST ``/cancel/{job_id}``, so a queued job never starts later with nobody waiting.

        RunPod answers 200 for a job that already finished too ("job is already done"), so cancelling
        a job in any state is safe.

        Raises:
            RunPodError: on an HTTP error, connection failure or timeout.
        """
        try:
            response = _http.request(
                httpx.post, f"{self.base_url}/cancel/{job_id}", headers=self._headers, timeout=timeout
            )
            response.raise_for_status()
        except httpx.HTTPStatusError as exc:
            raise RunPodError(
                f"RunPod cancel failed: {exc.response.status_code} {exc.response.text}",
                status_code=exc.response.status_code,
            ) from exc
        except httpx.RequestError as exc:
            raise RunPodError(
                f"RunPod cancel failed: {exc}", is_timeout=isinstance(exc, httpx.ReadTimeout), is_connection=True
            ) from exc

    def download_audio(self, url: str, timeout: float = 120.0) -> bytes:
        """Download raw audio bytes from a URL.

        Transient 5xx responses are retried like the other operations — an audio-CDN
        blip is as recoverable as a status-poll transient. No auth header is sent: the
        URL comes from RunPod's own output and is already pre-authorized (typically a
        presigned/public URL), so attaching the bearer token would only risk leaking
        it to an external host.

        Raises:
            RunPodError: on HTTP error, connection failure, or timeout.
        """
        try:
            response = _http.request(httpx.get, url, headers={}, timeout=timeout, follow_redirects=True)
            response.raise_for_status()
            return response.content
        except httpx.HTTPStatusError as exc:
            raise RunPodError(f"RunPod download failed: {exc.response.status_code}") from exc
        except httpx.RequestError as exc:
            raise RunPodError(
                f"RunPod download failed: {exc}", is_timeout=isinstance(exc, httpx.ReadTimeout), is_connection=True
            ) from exc

    def health(self, timeout: float = 5.0) -> bool:
        """Return ``True`` if GET ``/health`` answers with a 2xx.

        Used by the routing engine as a readiness probe, so any connection error or
        non-2xx counts as unavailable rather than raising — remote routing degrades
        to fallback/503 instead of surfacing a 500.
        """
        try:
            response = httpx.get(f"{self.base_url}/health", headers=self._headers, timeout=timeout)
        except httpx.RequestError:
            return False
        return response.is_success

    def health_details(self, timeout: float = 5.0) -> dict | None:
        """Return the parsed ``GET /health`` body, or ``None`` when unreachable.

        Richer companion to :meth:`health` for the compute status endpoint (US-11.4),
        which needs RunPod's worker/scaling detail — not just a reachable/not bool.
        RunPod answers with ``{"jobs": {...}, "workers": {...}}``. Any connection
        error, non-2xx, or unparseable body yields ``None`` so the caller reports
        the endpoint unavailable rather than surfacing a 500.
        """
        try:
            response = httpx.get(f"{self.base_url}/health", headers=self._headers, timeout=timeout)
        except httpx.RequestError:
            return None
        if not response.is_success:
            return None
        try:
            body = response.json()
        except ValueError:
            return None
        return body if isinstance(body, dict) else None

    def live_workers(self, timeout: float = 5.0) -> int | None:
        """How many of the endpoint's workers are idle, initializing, ready or running, from ``/health``.

        Zero means no worker is up or on its way (none at all, or only throttled or unhealthy ones), as when the
        account can't pay for one. None when ``/health`` can't be read, which says nothing either way.
        """
        details = self.health_details(timeout=timeout)
        workers = details.get("workers") if details else None
        if not isinstance(workers, dict):
            return None
        total = 0
        for state in LIVE_WORKER_STATES:
            count = workers.get(state, 0)
            if isinstance(count, int) and not isinstance(count, bool) and count > 0:
                total += count
        return total


def release_task_input(kwargs: dict[str, Any]) -> dict[str, Any]:
    """Map :meth:`AceStepClient.submit_task`-style keyword arguments onto ``/release_task`` fields: the worker's input
    on RunPod and on Modal (``modal_client``)."""
    params = dict(kwargs)
    params["audio_format"] = params.pop("format", None) or params.get("audio_format") or "wav"
    params["batch_size"] = params.pop("num_clips", None) or params.get("batch_size") or 2
    if params.get("model"):
        params["model"] = ace_step_model_name(params["model"])
    return release_task_fields(params)


def _named_files(output: Any) -> dict[str, str]:
    """The ``files`` map of a worker's output (name -> https link), keeping only entries that are both strings."""
    files = output.get("files") if isinstance(output, dict) else None
    if not isinstance(files, dict):
        return {}
    return {name: link for name, link in files.items() if isinstance(name, str) and isinstance(link, str) and link}


def _extract_audio_urls(output: Any) -> list[str]:
    """Pull reachable audio URLs out of a RunPod ``output`` payload.

    Accepts the shapes the worker (US-11.3) may emit: a bare list of URLs, a list of
    ``{"url"|"file"|"audio_url": ...}`` objects, or a dict carrying any of those under
    ``audio_urls``/``clips``/``outputs``. Worker-local URLs (``localhost`` etc.) are
    dropped as a safety net (see :data:`_LOCAL_HOSTS`).
    """
    return _drop_unreachable(_collect_audio_urls(output))


def _collect_audio_urls(output: Any) -> list[str]:
    """Pull every audio URL out of a RunPod ``output`` payload, reachable or not."""
    if not output:
        return []
    if isinstance(output, dict):
        direct = output.get("audio_urls")
        if isinstance(direct, list):
            return [url for url in direct if url]
        for key in ("clips", "outputs", "output"):
            nested = output.get(key)
            if isinstance(nested, list):
                return _urls_from_list(nested)
        return []
    if isinstance(output, list):
        return _urls_from_list(output)
    return []


def _drop_unreachable(urls: list[str]) -> list[str]:
    """Filter out worker-local URLs the platform cannot reach, logging any drops."""
    reachable = [url for url in urls if not _is_localhost_url(url)]
    dropped = len(urls) - len(reachable)
    if dropped:
        logger.warning(
            "Dropped %d worker-local audio URL(s) the platform cannot reach; "
            "the worker should upload clips to S3 (US-11.x)",
            dropped,
        )
    return reachable


def _is_localhost_url(url: str) -> bool:
    """True if ``url``'s host is a loopback/worker-local address."""
    try:
        host = urllib.parse.urlparse(url).hostname
    except ValueError:
        return False
    return host in _LOCAL_HOSTS


def _urls_from_list(items: list) -> list[str]:
    """Extract URL strings from a list of either plain strings or url-bearing dicts."""
    urls: list[str] = []
    for item in items:
        if isinstance(item, str) and item:
            urls.append(item)
        elif isinstance(item, dict):
            url = item.get("url") or item.get("file") or item.get("audio_url")
            if url:
                urls.append(url)
    return urls
