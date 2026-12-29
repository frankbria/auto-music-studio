"""A client for ACE Music's hosted song API (acemusic.ai/api-docs).

Three calls: submit a song task (``POST /v1/tasks``), read a task (``GET /v1/tasks/{id}``) and download a result
link (``/v1/dl/{token}``, which needs no key and redirects to a short-lived address). Each request makes exactly one
song.

The API key is sent only in the ``Authorization`` header and never appears in an error, a log line or a repr. An
error names only what ACE's error body says (its ``type``, ``code``, ``message`` and ``retryable``) and the HTTP
status.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://api.acemusic.ai/v1"
#: ACE's id for ACE Music v1.1 Preview.
V1_1_PREVIEW = "acemusic1.1-preview"
#: Where ACE's own limits sit (generate-song docs): checked before charging, so ACE never refuses what we accepted.
DURATION_MIN = 30
DURATION_MAX = 360
CAPTION_MAX = 2000
LYRICS_MAX = 5000

_TIMEOUT = httpx.Timeout(30.0, connect=10.0)
_DOWNLOAD_TIMEOUT = httpx.Timeout(120.0, connect=10.0)


@dataclass
class AceMusicError(Exception):
    """An answer from ACE other than success, or no answer at all (``status`` 0)."""

    status: int
    type: str = "unknown"
    message: str = ""
    retryable: bool = False
    code: str | None = None
    retry_after: float | None = None

    def __str__(self) -> str:
        what = self.type + (f"/{self.code}" if self.code else "")
        return f"ACE Music answered {self.status} {what}: {self.message}"[:400]

    @property
    def rate_limited(self) -> bool:
        """429: over the account's in-flight limit or ACE is busy. Nothing was charged; wait and resend."""
        return self.status == 429

    @property
    def account_problem(self) -> bool:
        """The account can't make songs until someone acts: out of balance, a bad key, the model not enabled."""
        return self.status in (401, 402, 403)


def _seconds(value: object) -> float | None:
    """A wait in seconds from ACE's ``retry_after_sec`` or a ``Retry-After`` header; None when it isn't one."""
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def _error(response: httpx.Response) -> AceMusicError:
    """ACE's error for a 4xx/5xx answer, whatever shape its body has: a body that isn't ACE's error object (an edge's
    HTML page, a bare string) still gives an error with the status, never an exception of another kind."""
    try:
        data = response.json()
    except ValueError:
        data = None
    body = data.get("error") if isinstance(data, dict) else None
    if isinstance(body, str):
        body = {"message": body}
    if not isinstance(body, dict):
        body = {}
    retry_after = _seconds(body.get("retry_after_sec"))
    if retry_after is None:
        retry_after = _seconds(response.headers.get("Retry-After"))
    code = body.get("code")
    retryable = body.get("retryable")
    return AceMusicError(
        status=response.status_code,
        type=str(body.get("type") or "unknown"),
        message=str(body.get("message") or "")[:300],
        retryable=retryable if isinstance(retryable, bool) else response.status_code >= 500,
        code=str(code) if code is not None else None,
        retry_after=retry_after,
    )


def _json_object(response: httpx.Response) -> dict[str, Any]:
    """A success answer's JSON object. Anything else (HTML from an edge, a list, a cut-off body) is an AceMusicError
    marked retryable: a resent submit carries the same idempotency key, so it can't make a second song."""
    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise AceMusicError(
            status=response.status_code, type="bad_response", message="the answer wasn't a JSON object", retryable=True
        )
    return data


class AceMusicClient:
    """Synchronous calls to ACE's API; the job processor runs them in a thread."""

    def __init__(self, api_key: str, *, base_url: str = DEFAULT_BASE_URL, transport: httpx.BaseTransport | None = None):
        if not api_key:
            raise ValueError("ACE Music needs an API key")
        self._base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._transport = transport

    def __repr__(self) -> str:  # never the key
        return f"AceMusicClient(base_url={self._base_url!r})"

    def _client(self, timeout: httpx.Timeout) -> httpx.Client:
        return httpx.Client(timeout=timeout, transport=self._transport, follow_redirects=True)

    def _send(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        try:
            with self._client(_TIMEOUT) as client:
                response = client.request(method, url, **kwargs)
        except httpx.HTTPError as exc:
            # No answer: the request may or may not have reached ACE, so it is retryable (an idempotency key makes
            # a resent submit safe).
            raise AceMusicError(status=0, type="network", message=type(exc).__name__, retryable=True) from None
        if response.status_code >= 400:
            raise _error(response)
        return response

    def submit(self, params: dict[str, Any], *, idempotency_key: str) -> str:
        """Submit one song task; returns ACE's task id.

        ``params`` is ACE's ``params`` object (model, caption, lyrics, duration_sec, formats …). The same
        ``idempotency_key`` with the same body returns the original task instead of making (and charging) another.
        """
        response = self._send(
            "POST",
            f"{self._base_url}/tasks",
            json={"capability": "song_generate", "params": params},
            headers={**self._headers, "Idempotency-Key": idempotency_key},
        )
        task_id = _json_object(response).get("task_id")
        if not isinstance(task_id, str) or not task_id:
            raise AceMusicError(
                status=response.status_code, type="bad_response", message="no task_id in the answer", retryable=True
            )
        return task_id

    def get_task(self, task_id: str) -> dict[str, Any]:
        """The task as ACE reports it: ``status`` is queued, running, streaming, succeeded or failed."""
        return _json_object(self._send("GET", f"{self._base_url}/tasks/{task_id}", headers=self._headers))

    def download(self, url: str) -> bytes:
        """Fetch a result link. It needs no key (the link is the credential), so none is sent."""
        try:
            with self._client(_DOWNLOAD_TIMEOUT) as client:
                response = client.get(url)
        except httpx.HTTPError as exc:
            raise AceMusicError(status=0, type="network", message=type(exc).__name__, retryable=True) from None
        if response.status_code >= 400:
            raise _error(response)
        return response.content


def song_links(task: dict[str, Any]) -> dict[str, str | None]:
    """The one song's links from a succeeded task: ``{"mp3": audio_url, "wav": wav_url, "flac": flac_url}``.

    ``audio_url`` is the mp3 (a wav instead if the mp3 couldn't be made, with a warning); ``wav_url`` and ``flac_url``
    are present only when asked for in ``formats``.
    """
    songs = (task.get("result") or {}).get("songs") or []
    song = songs[0] if songs and isinstance(songs[0], dict) else {}
    return {"mp3": song.get("audio_url"), "wav": song.get("wav_url"), "flac": song.get("flac_url")}


def audio_format(data: bytes, fallback: str) -> str:
    """The format of downloaded audio from its first bytes, as ACE's links don't say: wav, flac or mp3."""
    if data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return "wav"
    if data[:4] == b"fLaC":
        return "flac"
    if data[:3] == b"ID3" or (len(data) > 1 and data[0] == 0xFF and data[1] & 0xE0 == 0xE0):
        return "mp3"
    return fallback
