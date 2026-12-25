"""HTTP client for ACE-Step server (US-2.2, US-2.3).

ACE-Step 1.5 API contract:
- All responses are wrapped: {"data": ..., "code": 200, "error": null, ...}
- POST /release_task  → submit a generation task
- POST /query_result  → poll task status (body: {"task_id_list": [id]})
  - status integers: 0=queued/running, 1=succeeded, 2=failed
  - result field is a JSON string containing [{file: "/v1/audio?path=..."}]
- GET  /v1/stats      → server statistics
- GET  /v1/audio?path=... → download audio file
"""

from __future__ import annotations

import json as _json
from typing import Literal

import httpx

from acemusic import _http
from acemusic.constants import ace_step_model_name
from acemusic.engine_request import WRITE_LYRICS, has_sung_words, release_task_fields, vocal_hint_query

TaskType = Literal["text2music", "cover", "repaint", "extract", "lego", "complete", "mashup"]


class AceStepError(Exception):
    """Raised when the ACE-Step API returns an error or is unreachable.

    Two flags classify transport failures so callers can distinguish them from
    API/HTTP-status errors without sniffing the message text (e.g. a 500 whose
    body happens to mention "connection"):

    - ``is_connection`` is True for any transport-level failure (connection
      refused, DNS failure, timeout) — i.e. the request never got an HTTP
      response. API/HTTP-status errors leave it False.
    - ``is_timeout`` is True only for a *read* timeout: the connection was
      established but the server was slow to respond (e.g. loading models on a
      cold start). Connect timeouts and refused/DNS failures leave it False so
      an unreachable host still fast-fails.
    """

    def __init__(self, message: str, *, is_timeout: bool = False, is_connection: bool = False) -> None:
        super().__init__(message)
        self.is_timeout = is_timeout
        self.is_connection = is_connection


class AceStepClient:
    """Reusable HTTP client for the ACE-Step API."""

    def __init__(self, base_url: str, api_key: str | None = None) -> None:
        """Initialise the client with a base URL and optional API key."""
        self.base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    def get_stats(self, timeout: float = 5.0) -> dict:
        """Call GET /v1/stats and return a normalised stats dict.

        Returns:
            dict with keys: models (list), active_jobs (int), avg_job_time (float|None)

        Raises:
            httpx.TimeoutException: if the server does not respond in time.
            httpx.HTTPStatusError: if the server returns a non-2xx status.
        """
        response = _http.request(
            httpx.get, f"{self.base_url}/v1/stats", headers=self._headers, timeout=timeout, retries=0
        )
        response.raise_for_status()
        outer = response.json()
        data = outer.get("data", outer)
        jobs = data.get("jobs", {})
        return {
            "models": [m.get("name") for m in data.get("models", [])],
            "active_jobs": jobs.get("running", data.get("active_jobs", 0)),
            "avg_job_time": data.get("avg_job_seconds", data.get("avg_job_time")),
        }

    def submit_task(
        self,
        prompt: str,
        num_clips: int = 2,
        audio_duration: float | None = None,
        format: str = "wav",
        style: str | None = None,
        lyrics: str | None = None,
        vocal_language: str | None = None,
        instrumental: bool = False,
        bpm: int | str | None = None,
        key: str | None = None,
        time_signature: str | None = None,
        seed: int | None = None,
        inference_steps: int | None = None,
        weirdness: int | None = None,
        style_influence: int | None = None,
        thinking: bool = False,
        model: str | None = None,
        mode: str | None = None,
        sound_type: str | None = None,
        task_type: TaskType = "text2music",
        src_audio_path: str | None = None,
        ref_audio_path: str | None = None,
        blend_mode: str | None = None,
        repainting_start: float | None = None,
        repainting_end: float | None = None,
    ) -> str:
        """Submit a generation task via POST /release_task and return the task_id.

        Args:
            prompt: Text description of the music.
            num_clips: Number of audio clips to generate (maps to batch_size).
            audio_duration: Target duration in seconds, or None for server default.
            format: Output audio format (maps to audio_format).
            style: Comma-separated style descriptors (e.g. "dark electro, punchy drums").
            lyrics: Inline lyrics text (may include structure tags like [Verse]).
            vocal_language: ISO 639-1 vocal language code (e.g. "en", "ja").
            instrumental: If True, suppresses vocals.
            bpm: Tempo in BPM (60–180) or "auto".
            key: Tonal center (e.g. "C major") or "any".
            time_signature: Meter (e.g. "4/4", "3/4", "6/8", "5/4", "7/8").
            seed: Fixed seed for reproducibility (-1 or None for random).
            inference_steps: Number of diffusion steps (Turbo: 8, Standard: 32–64).
            weirdness: Deviation from conventional structures (0–100).
            style_influence: Adherence to style descriptors (0–100).
            thinking: If True, enables Chain-of-Thought mode.
            model: ACE-Step model variant key (e.g. "turbo", "xl-base"). None uses server default.
            mode: Generation mode (e.g. "sound" for sounds mode). None uses server default.
            sound_type: Sound type for sounds mode ("one-shot" or "loop"). None uses server default.
            task_type: ACE-Step task type. Defaults to "text2music"; use "repaint" for extend/edit.
            src_audio_path: Server-side path to source audio (for repaint/cover/complete/mashup tasks).
            ref_audio_path: Server-side path to the second source audio (mashup tasks combine src + ref).
            blend_mode: Blend strategy for mashup tasks ("layered", "sequential", "ai-guided").
            repainting_start: Region start (seconds) for repaint tasks.
            repainting_end: Region end (seconds) for repaint tasks.

        Raises:
            AceStepError: on HTTP error, connection failure, or missing task_id.
            ValueError: when task_type='repaint' is requested without src_audio_path, or
                when task_type='mashup' is requested without both src_audio_path and ref_audio_path.
        """
        if task_type == "repaint" and src_audio_path is None:
            raise ValueError("src_audio_path is required when task_type='repaint'")
        if task_type == "mashup" and (src_audio_path is None or ref_audio_path is None):
            raise ValueError("Both src_audio_path and ref_audio_path are required when task_type='mashup'")

        payload: dict = {"prompt": prompt, "batch_size": num_clips, "audio_format": format}
        if audio_duration is not None:
            payload["audio_duration"] = audio_duration
        if style is not None:
            payload["style"] = style
        if lyrics is not None:
            payload["lyrics"] = lyrics
        if vocal_language is not None:
            payload["vocal_language"] = vocal_language
        if instrumental:
            payload["instrumental"] = True
        if bpm is not None:
            payload["bpm"] = bpm
        if key is not None:
            payload["key"] = key
        if time_signature is not None:
            payload["time_signature"] = time_signature
        if seed is not None:
            payload["seed"] = seed
        if inference_steps is not None:
            payload["inference_steps"] = inference_steps
        if weirdness is not None:
            payload["weirdness"] = weirdness
        if style_influence is not None:
            payload["style_influence"] = style_influence
        if thinking:
            payload["thinking"] = True
        if model is not None:
            # "turbo" is the app's name; ACE-Step only recognises its checkpoint directory name.
            payload["model"] = ace_step_model_name(model)
        if mode is not None:
            payload["mode"] = mode
        if sound_type is not None:
            payload["sound_type"] = sound_type
        # ACE-Step defaults to text2music server-side; omit to avoid changing
        # existing behavior for the generate command. If the server ever changes
        # its default, switch this to always send task_type.
        if task_type != "text2music":
            payload["task_type"] = task_type
        if src_audio_path is not None:
            payload["src_audio_path"] = src_audio_path
        if ref_audio_path is not None:
            payload["ref_audio_path"] = ref_audio_path
        if blend_mode is not None:
            payload["blend_mode"] = blend_mode
        if repainting_start is not None:
            payload["repainting_start"] = repainting_start
        if repainting_end is not None:
            payload["repainting_end"] = repainting_end
        payload = release_task_fields(payload)
        try:
            if payload.pop(WRITE_LYRICS, False):
                payload["lyrics"] = self._write_lyrics(payload)
            response = _http.request(
                httpx.post,
                f"{self.base_url}/release_task",
                headers=self._headers,
                json=payload,
                timeout=30.0,
                retries=0,
            )
            response.raise_for_status()
            outer = response.json()
            data = outer.get("data", outer)
            task_id = data.get("task_id") or data.get("id")
            if not task_id:
                raise AceStepError(f"No task_id in response: {data}")
            return task_id
        except httpx.HTTPStatusError as exc:
            raise AceStepError(f"Submit failed: {exc.response.status_code} {exc.response.text}") from exc
        except httpx.RequestError as exc:
            raise AceStepError(
                f"Submit failed: {exc}", is_timeout=isinstance(exc, httpx.ReadTimeout), is_connection=True
            ) from exc

    def _write_lyrics(self, payload: dict) -> str:
        """Ask ACE-Step's /v1/create_sample for lyrics for a song with vocals and none given.

        The song is then made with the payload's own length: ACE-Step's sample mode would
        choose its own (see acemusic.engine_request). Lyrics with no words to sing (only
        section tags) are asked for once more with a vocal hint. Raises AceStepError when
        they still have none, so a song meant to have vocals isn't quietly made instrumental.
        """
        prompt = str(payload.get("prompt") or "").strip()
        lyrics, error = self._create_sample_lyrics(prompt, payload)
        if not has_sung_words(lyrics):
            lyrics, error = self._create_sample_lyrics(vocal_hint_query(prompt), payload)
        if not has_sung_words(lyrics):
            if isinstance(lyrics, str) and lyrics.strip():
                reason = "it wrote only section tags, no words to sing"
            else:
                reason = error or "no lyrics returned"
            raise AceStepError(f"ACE-Step could not write lyrics: {reason}")
        return lyrics

    def _create_sample_lyrics(self, query: str, payload: dict) -> tuple[object, object]:
        """Ask /v1/create_sample for lyrics; return (lyrics, error) as the answer gives them."""
        body: dict = {"query": query, "instrumental": False}
        if payload.get("vocal_language") is not None:
            body["vocal_language"] = payload["vocal_language"]
        if payload.get("lm_temperature") is not None:
            body["temperature"] = payload["lm_temperature"]
        response = _http.request(
            httpx.post,
            f"{self.base_url}/v1/create_sample",
            headers=self._headers,
            json=body,
            timeout=300.0,  # the language model writes the lyrics inside this request
            retries=0,
        )
        response.raise_for_status()
        outer = response.json()
        data = outer.get("data") if isinstance(outer, dict) else None
        lyrics = data.get("lyrics") if isinstance(data, dict) else None
        error = outer.get("error") if isinstance(outer, dict) else None
        return lyrics, error

    def query_result(self, task_id: str, timeout: float = 10.0) -> dict:
        """Poll POST /query_result for task status and return a normalised result dict.

        Returns:
            dict with keys:
              - status: "pending" | "completed" | "failed"
              - audio_urls: list of fully-qualified audio URLs (empty until completed)
              - error: error message string or None

        Raises:
            AceStepError: on HTTP error or connection failure.
        """
        try:
            response = _http.request(
                httpx.post,
                f"{self.base_url}/query_result",
                headers=self._headers,
                json={"task_id_list": [task_id]},
                timeout=timeout,
                retries=0,
            )
            response.raise_for_status()
            outer = response.json()
            items = outer.get("data", [])
            item = items[0] if isinstance(items, list) and items else {}

            # Map integer status (0=running, 1=succeeded, 2=failed) to string
            raw_status = item.get("status", 0)
            if isinstance(raw_status, int):
                status_map = {0: "pending", 1: "completed", 2: "failed"}
                status_str = status_map.get(raw_status, "pending")
            else:
                status_str = raw_status  # pass through if already a string

            # result is a JSON string containing a list of {file: "/v1/audio?path=..."}
            result_raw = item.get("result", "[]")
            try:
                clips = _json.loads(result_raw) if isinstance(result_raw, str) else result_raw or []
            except Exception:
                clips = []

            audio_urls = [
                f"{self.base_url}{c['file']}" if c.get("file", "").startswith("/") else c.get("file", "")
                for c in (clips if isinstance(clips, list) else [])
                if c.get("file")
            ]

            return {"status": status_str, "audio_urls": audio_urls, "error": item.get("error")}
        except httpx.HTTPStatusError as exc:
            raise AceStepError(f"Query failed: {exc.response.status_code} {exc.response.text}") from exc
        except httpx.RequestError as exc:
            raise AceStepError(
                f"Query failed: {exc}", is_timeout=isinstance(exc, httpx.ReadTimeout), is_connection=True
            ) from exc

    def download_audio(self, url: str, timeout: float = 120.0) -> bytes:
        """Download raw audio bytes from a URL.

        Raises:
            AceStepError: on HTTP error or connection failure.
        """
        try:
            response = _http.request(
                httpx.get, url, headers=self._headers, timeout=timeout, follow_redirects=True, retries=0
            )
            response.raise_for_status()
            return response.content
        except httpx.HTTPStatusError as exc:
            raise AceStepError(f"Download failed: {exc.response.status_code}") from exc
        except httpx.RequestError as exc:
            raise AceStepError(
                f"Download failed: {exc}", is_timeout=isinstance(exc, httpx.ReadTimeout), is_connection=True
            ) from exc
