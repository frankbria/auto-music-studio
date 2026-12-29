"""The API's side of the Modal backup song engine (``deploy/modal/ams_songs.py``).

The deployed function ``generate(job_input, job_id)`` runs the same worker image as RunPod and returns the song's
audio itself: ``{"status": "completed", "clips": [{"format", "bytes"}]}``, or ``{"status": "failed", "error"}``.
Modal is given no storage credentials, so this client hands the bytes back for the API to store.

* **Credentials:** the client is built with ``modal.Client.from_credentials`` from the API's settings, never from the
  environment, so nothing else in the API's environment reaches Modal. The token is never logged or put in an error.
* **Refused at the start** (:class:`ModalRefusedError`): Modal turned the call away before it ran: a budget or quota
  limit (``ResourceExhaustedError``), a bad token, an app that isn't deployed, or Modal being unreachable. Nothing ran,
  so there is nothing to cancel; the job fails as "temporarily unavailable" and is refunded, with no retry.
* Error text names only the kind of failure (the exception's class), never the request or the token.
"""

from __future__ import annotations

import logging
from typing import Any

from acemusic.runpod_client import release_task_input

logger = logging.getLogger(__name__)


class ModalError(Exception):
    """A Modal call failed. ``str()`` carries no request text and no token."""


class ModalRefusedError(ModalError):
    """Modal refused to start the call. ``budget`` is True for a budget, spend or quota limit."""

    def __init__(self, message: str, *, budget: bool = False) -> None:
        super().__init__(message)
        self.budget = budget


def _kind(exc: BaseException) -> str:
    return type(exc).__name__


class ModalClient:
    """Spawn the song function, read its result, cancel it. Synchronous; the job processor runs it in a thread."""

    def __init__(self, token_id: str, token_secret: str, *, app: str, function: str, sdk: Any = None) -> None:
        if not token_id or not token_secret:
            raise ValueError("Modal needs a token id and secret")
        if sdk is None:  # imported here so the API starts, and its tests run, without Modal's client loaded
            import modal as sdk
        self._sdk = sdk
        self._token = (token_id, token_secret)
        self._app = app
        self._function = function
        self._client: Any = None

    def __repr__(self) -> str:  # never the token
        return f"ModalClient(app={self._app!r}, function={self._function!r})"

    def _modal_client(self) -> Any:
        if self._client is None:
            self._client = self._sdk.Client.from_credentials(*self._token)
        return self._client

    def spawn(self, job_input: dict[str, Any], job_id: str) -> str:
        """Start one song; returns Modal's call id. Raises :class:`ModalRefusedError` when Modal won't start it."""
        try:
            fn = self._sdk.Function.from_name(self._app, self._function, client=self._modal_client())
            call = fn.spawn(job_input, job_id)
        except Exception as exc:
            budget = isinstance(exc, self._sdk.exception.ResourceExhaustedError)
            raise ModalRefusedError(f"Modal refused the song: {_kind(exc)}", budget=budget) from None
        return str(call.object_id)

    def submit_song(self, job_id: str, **kwargs: Any) -> str:
        """Start one song from the processor's submit kwargs, as RunPod is given them (``/release_task`` fields)."""
        return self.spawn(release_task_input(kwargs), job_id)

    def result(self, call_id: str) -> dict[str, Any] | None:
        """The call's result once it has finished, or None while it runs.

        Raises :class:`ModalError` when the result can't be read (expired, the call failed or was cancelled, or Modal
        is unreachable); the caller fails the job, refunded.
        """
        try:
            call = self._sdk.FunctionCall.from_id(call_id, client=self._modal_client())
            out = call.get(timeout=0)
        except TimeoutError:  # Python's own, which Modal 1.7.1 raises for a call still running (poll_function)
            return None
        except Exception as exc:
            raise ModalError(f"Modal result unavailable: {_kind(exc)}") from None
        if not isinstance(out, dict):
            raise ModalError("Modal returned an answer that isn't the song function's")
        return out

    def cancel(self, call_id: str) -> None:
        """Cancel the call, so a song given up on doesn't keep its GPU (and Modal's budget) busy. Never raises."""
        try:
            self._sdk.FunctionCall.from_id(call_id, client=self._modal_client()).cancel()
        except Exception as exc:
            logger.error("Could not cancel Modal call %s: %s; it may still run", call_id, _kind(exc))
