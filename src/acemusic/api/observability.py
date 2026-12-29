"""Structured logs with request ids, and error tracking (US-28.5, #342).

Every log line is one JSON object: ``ts``, ``level``, ``logger``, ``message``, the ``request_id`` and ``user_id`` of
the request it belongs to (when it belongs to one), and ``exc`` for an exception. The request id comes from an
incoming ``X-Request-ID`` (when it looks like one) or is generated, and goes back on the response, so a user's error
reference, the access line and the traceback can be joined. Uvicorn's own access log can't see the request id, so
this module writes the access line and the image runs uvicorn with ``--no-access-log``.

Sentry is initialised only when ``ACEMUSIC_API_SENTRY_DSN`` is set; each event is tagged with the request id, and
carries no cookies, headers, request body, query string, user or local variables.
"""

import json
import logging
import os
import re
import time
import urllib.parse
import uuid
from contextvars import ContextVar
from datetime import datetime, timezone

import sentry_sdk
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .settings import ApiSettings

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)
user_id_var: ContextVar[str | None] = ContextVar("user_id", default=None)

_SAFE_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{8,64}")
_access = logging.getLogger("acemusic.access")


_base_factory = logging.getLogRecordFactory()


def _stamped_record(*args, **kwargs) -> logging.LogRecord:
    """Stamp the request and user ids on each record as it is made: a handler may format it later, elsewhere."""
    record = _base_factory(*args, **kwargs)
    record.request_id = request_id_var.get()
    record.user_id = user_id_var.get()
    return record


if getattr(_base_factory, "__name__", None) != _stamped_record.__name__:
    logging.setLogRecordFactory(_stamped_record)


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, object] = {
            **getattr(record, "fields", {}),
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key in ("request_id", "user_id"):
            value = getattr(record, key, None)
            if value:
                entry[key] = value
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str)


QUIET_HTTP_LOGGERS = ("httpx", "httpcore")


def configure_logging(settings: ApiSettings) -> None:
    """Send the app's and uvicorn's logs through one JSON handler on stderr, unless plain text was asked for."""
    # httpx logs every request's full address at INFO, and some addresses are credentials in themselves: an ACE
    # Music result link, a signed storage link. Only its warnings are kept, in either format.
    for name in QUIET_HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    if settings.log_format != "json":
        return
    root = logging.getLogger()
    # Added beside any handler already there (a test runner's capture), and only once per process.
    if not any(isinstance(h.formatter, JsonFormatter) for h in root.handlers):
        handler = logging.StreamHandler()
        handler.setFormatter(JsonFormatter())
        root.addHandler(handler)
    root.setLevel(settings.log_level)
    # The app's and uvicorn's loggers write through the root's JSON handler, not handlers of their own. uvicorn's
    # access logger is left alone: `--no-access-log` turns it off, and the app writes its own access line.
    for name in ("acemusic", "uvicorn", "uvicorn.error"):
        named = logging.getLogger(name)
        named.handlers = [h for h in named.handlers if isinstance(h.formatter, JsonFormatter)]
        named.propagate = True


def configure_error_tracking(settings: ApiSettings) -> None:
    """Report unhandled exceptions to Sentry when a DSN is configured; nothing otherwise."""
    if not settings.sentry_dsn:
        return

    # For events captured inside a request; an unhandled error is captured after the contextvar is reset, and gets
    # its tag from the `set_tag` in RequestIdMiddleware instead.
    def tag_request(event: dict, _hint: dict) -> dict:
        request_id = request_id_var.get()
        if request_id:
            event.setdefault("tags", {})["request_id"] = request_id
        return scrub_event(event)

    # What leaves the API is limited here, not only in Sentry's project settings: no personal data, no request
    # bodies, no local variables from stack frames, and no tracing. `scrub_event` is a second guard on top.
    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        release=os.environ.get("ACEMUSIC_BUILD_SHA") or None,
        traces_sample_rate=0.0,
        send_default_pii=False,
        max_request_body_size="never",
        include_local_variables=False,
        before_send=tag_request,
    )


# The parts of an event's `request` that are kept: which route failed, not who asked or what they sent.
_KEPT_REQUEST_FIELDS = ("method", "url")
# The parts of a breadcrumb's data that are kept: the call it records, not what it carried. Its URL keeps only the
# scheme and host: some links are credentials in their path (an ACE Music result link, a signed storage link).
_KEPT_BREADCRUMB_DATA = ("method", "url", "status_code")
# What can name a person in free text (a log message, an exception's value): an email address, a database id, and
# the query string or fragment of a URL.
_IDENTIFIERS = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+|\b[0-9a-fA-F]{24}\b")
_URL_QUERY = re.compile(r"(https?://[^\s?#\"']+)[?#][^\s\"']*")


def _without_query(url: str) -> str:
    return url.split("?", 1)[0].split("#", 1)[0]


def _origin(url: str) -> str:
    """``https://host`` of a URL: no path, query or fragment."""
    parts = urllib.parse.urlsplit(url)
    return f"{parts.scheme}://{parts.netloc.rsplit('@', 1)[-1]}" if parts.scheme and parts.netloc else "[url]"


def _redact(text: object) -> object:
    """``text`` with emails, database ids and URL query strings replaced; anything that isn't text as it is."""
    if not isinstance(text, str):
        return text
    return _IDENTIFIERS.sub("[redacted]", _URL_QUERY.sub(r"\1", text))


def _scrub_breadcrumb(crumb: dict) -> dict:
    kept = {key: crumb[key] for key in ("type", "category", "level", "timestamp") if key in crumb}
    if "message" in crumb:
        kept["message"] = _redact(crumb["message"])
    data = crumb.get("data")
    if isinstance(data, dict):
        kept["data"] = {key: data[key] for key in _KEPT_BREADCRUMB_DATA if key in data}
        if isinstance(kept["data"].get("url"), str):
            kept["data"]["url"] = _origin(kept["data"]["url"])
    return kept


def scrub_event(event: dict) -> dict:
    """Drop what could identify a person or carry what they sent.

    The request keeps only its method and path; the user, `extra` and a log message's arguments go; log messages,
    exception values and breadcrumb messages lose emails, database ids and URL query strings; breadcrumbs keep only
    their kind, message and call. The logging integration sends log lines as events and breadcrumbs, and the app
    logs user ids, so those parts need it as much as the request does.
    """
    request = event.get("request")
    if isinstance(request, dict):
        kept = {key: request[key] for key in _KEPT_REQUEST_FIELDS if key in request}
        if isinstance(kept.get("url"), str):
            kept["url"] = _without_query(kept["url"])
        event["request"] = kept
    event.pop("user", None)
    event.pop("extra", None)
    if "message" in event:
        event["message"] = _redact(event["message"])
    logentry = event.get("logentry")
    if isinstance(logentry, dict):
        logentry.pop("params", None)
        for key in ("message", "formatted"):
            if key in logentry:
                logentry[key] = _redact(logentry[key])
    for exception in (event.get("exception") or {}).get("values") or []:
        if isinstance(exception, dict) and "value" in exception:
            exception["value"] = _redact(exception["value"])
    breadcrumbs = event.get("breadcrumbs")
    values = breadcrumbs.get("values") if isinstance(breadcrumbs, dict) else breadcrumbs
    if isinstance(values, list):
        scrubbed = [_scrub_breadcrumb(crumb) for crumb in values if isinstance(crumb, dict)]
        if isinstance(breadcrumbs, dict):
            breadcrumbs["values"] = scrubbed
        else:
            event["breadcrumbs"] = scrubbed
    return event


class RequestIdMiddleware:
    """Give each request an id, echo it as ``X-Request-ID``, and write one access line when it finishes."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        incoming = dict(scope["headers"]).get(b"x-request-id", b"").decode("latin-1")
        request_id = incoming if _SAFE_REQUEST_ID.fullmatch(incoming) else uuid.uuid4().hex
        # Also on Sentry's and the ASGI scope: an unhandled error is captured and answered after this context is gone.
        sentry_sdk.set_tag("request_id", request_id)
        scope.setdefault("state", {})["request_id"] = request_id
        request_token = request_id_var.set(request_id)
        user_token = user_id_var.set(None)
        started = time.perf_counter()
        status = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"] = [*message.get("headers", []), (b"x-request-id", request_id.encode())]
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            # Health probes come every 30 s from Docker and the uptime check; at INFO they would bury real traffic.
            _access.log(
                logging.DEBUG if scope["path"].endswith("/health") else logging.INFO,
                "%s %r %s",
                scope["method"],
                scope["path"],
                status,
                extra={
                    "fields": {
                        "method": scope["method"],
                        "path": scope["path"],
                        "status": status,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    }
                },
            )
            user_id_var.reset(user_token)
            request_id_var.reset(request_token)
