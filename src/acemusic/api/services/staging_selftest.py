"""Check that editing jobs can stage a source song for RunPod, end to end, from inside the API container.

    docker compose exec api python -m acemusic.api.services.staging_selftest

It uses the app's own settings and :class:`SourceStager`, exactly as an editing job does:

1. upload a tiny object under ``runpod/sources/selftest-<uuid>/`` and presign a GET link for it;
2. fetch the link over https, as the GPU worker would, and compare the bytes;
3. delete the object;
4. check the link now answers 404, so the delete really happened.

It prints ``OK`` and exits 0, or names the step that failed with the exception's class and exits 1 (2 when staging
isn't configured). It never prints a key, a secret or a link: a presigned link's query string is a credential. Only
object-level calls are made (put, presign, get, delete); nothing touches the bucket itself.
"""

from __future__ import annotations

import sys
import tempfile
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from ..settings import ApiSettings
from .source_staging import SourceStager, StagingError

#: A recognisable payload, small enough to cost nothing.
PAYLOAD = b"ace-music staging self-test\n"

Fetch = Callable[[str], httpx.Response]


def _fetch(url: str) -> httpx.Response:
    # As the worker does (docker/handler.py): no redirects followed, no credentials beyond the link itself.
    return httpx.get(url, follow_redirects=False, timeout=30.0)


class _StepFailed(Exception):
    def __init__(self, step: str, detail: str) -> None:
        super().__init__(f"{step}: {detail}")


def run(stager: SourceStager, fetch: Fetch = _fetch, out: Any = sys.stdout) -> int:
    """Run the four steps with ``stager``; returns the exit code."""
    with tempfile.TemporaryDirectory(prefix="staging-selftest-") as folder:
        source = Path(folder) / "selftest.txt"
        source.write_bytes(PAYLOAD)
        try:
            _steps(stager, source, fetch)
        except _StepFailed as failure:
            print(f"FAILED at {failure}", file=out)
            return 1
        finally:
            _remove_leftovers(stager, out)
    print("OK: staged, fetched over https, matched, deleted", file=out)
    return 0


def _remove_leftovers(stager: SourceStager, out: Any) -> None:
    """Delete whatever a failed run left staged. Not ``stager.cleanup()``: that logs the key and a traceback, and
    this test prints nothing but step names and exception classes. The bucket's 1-day expiry backs up a refusal."""
    for key in stager.keys:
        try:
            stager.delete(key)
        except Exception as exc:  # noqa: BLE001
            print(
                f"Also couldn't remove the test object ({type(exc).__name__}); the bucket's 1-day expiry will.",
                file=out,
            )


def _steps(stager: SourceStager, source: Path, fetch: Fetch) -> None:
    try:
        link = stager.stage(source)
    except StagingError as exc:
        # Its own text names only the cause's class, never a key or link.
        raise _StepFailed("upload and presign", str(exc)) from None
    except Exception as exc:  # noqa: BLE001 - anything else: its class only, since its text could hold anything
        raise _StepFailed("upload and presign", type(exc).__name__) from None
    if not link.startswith("https://"):
        raise _StepFailed("presign", "the link isn't https (check ACEMUSIC_API_STAGING_ENDPOINT_URL)")
    [key] = stager.keys

    try:
        response = fetch(link)
    except Exception as exc:  # noqa: BLE001
        raise _StepFailed("fetch over https", type(exc).__name__) from None
    if response.status_code != 200:
        raise _StepFailed("fetch over https", f"HTTP {response.status_code}")
    if response.content != PAYLOAD:
        raise _StepFailed("compare", f"got {len(response.content)} bytes, not the {len(PAYLOAD)} uploaded")

    try:
        stager.delete(key)
    except Exception as exc:  # noqa: BLE001
        raise _StepFailed("delete", type(exc).__name__) from None

    try:
        after = fetch(link)
    except Exception as exc:  # noqa: BLE001
        raise _StepFailed("check the delete", type(exc).__name__) from None
    if after.status_code != 404:
        raise _StepFailed("check the delete", f"the object still answers HTTP {after.status_code}, not 404")


def main() -> int:
    settings = ApiSettings()
    if not settings.staging_enabled:
        print("FAILED at settings: staging isn't configured (the four ACEMUSIC_API_STAGING_* settings)")
        return 2
    return run(SourceStager.from_settings(settings, f"selftest-{uuid.uuid4().hex}"))


if __name__ == "__main__":
    raise SystemExit(main())
