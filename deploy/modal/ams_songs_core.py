"""One song on Modal: the body of the backup song engine's function, kept apart from Modal so it can be tested
without it (``deploy/modal/ams_songs.py`` is the Modal app around it).

The function runs the same worker as RunPod, ``docker/handler.py`` in the same image, with no storage settings: the
handler then answers the worker-local addresses of the clips, which are fetched here and returned as bytes. Our API
stores them, so Modal holds no storage credentials (advisor, 29 Dec 2026).

Nothing here logs: a song's prompt, style and lyrics must never reach a log Modal keeps. A failure is returned as
the handler's own message, which names the step that failed, never the request.
"""

from __future__ import annotations

import sys
from types import ModuleType
from typing import Any

#: Where the image keeps the worker (``docker/Dockerfile``: ``COPY handler.py /app/handler.py``).
WORKER_DIR = "/app"
#: Modal's limit on a call's result is 100 MB (modal.com/docs/guide/troubleshooting); the clips must fit under it
#: with room for the envelope.
MAX_RESULT_BYTES = 90 * 1024 * 1024

SONGS_ONLY = "Only songs run on Modal: stems and MIDI run on RunPod."
TOO_BIG = "The song's audio came to more than Modal can return (90 MB)."
NO_AUDIO = "The worker finished without any audio."
NOT_LOCAL = "The worker answered an address outside its own server, which Modal doesn't fetch."


def load_worker() -> ModuleType:
    """The image's ``handler`` module."""
    if WORKER_DIR not in sys.path:
        sys.path.insert(0, WORKER_DIR)
    import handler

    return handler


def failure(message: str) -> dict[str, Any]:
    return {"status": "failed", "error": message, "clips": []}


def run_song(job_input: dict, job_id: str, worker: ModuleType) -> dict[str, Any]:
    """Make one song request's clips with ``worker`` and return them.

    ``{"status": "completed", "clips": [{"format": "wav", "bytes": b"..."}]}``, or
    ``{"status": "failed", "error": "...", "clips": []}``.
    """
    if "worker_task" in (job_input or {}):
        return failure(SONGS_ONLY)
    out = worker.handler({"input": job_input, "id": job_id})
    if out.get("status") != "completed":
        return failure(str(out.get("error") or "The song failed on the worker."))
    clips: list[dict[str, Any]] = []
    total = 0
    for url in out.get("audio_urls") or []:
        if not worker._is_worker_local(url):
            return failure(NOT_LOCAL)
        data = worker._download_clip(url)
        total += len(data)
        if total > MAX_RESULT_BYTES:
            return failure(TOO_BIG)
        clips.append({"format": worker._audio_ext(url).lstrip(".").lower() or "wav", "bytes": data})
    if not clips:
        return failure(NO_AUDIO)
    return {"status": "completed", "clips": clips}
