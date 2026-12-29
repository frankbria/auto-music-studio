"""RunPod serverless handler for ACE-Step-1.5 (US-11.3).

Bridges RunPod's serverless interface to the ACE-Step REST API. On the first
invocation it spawns the ACE-Step API server (``uv run acestep-api``) as a
subprocess from the project installed in the image at ``/app/ACE-Step-1.5`` (so
``uv run`` finds its ``pyproject.toml`` + venv), with ``HF_HOME`` pointed at the
RunPod Network Volume (``/runpod-volume`` on serverless, ``/workspace`` on pods) so
model *weights* load from the mount and are never baked into the image. It waits
for the server to become healthy, then proxies each generation request:

    RunPod event → POST /release_task → poll POST /query_result → audio URLs

This handler speaks the *real* ACE-Step 1.5 API contract (see
``acemusic.client.AceStepClient``), not the simplified sketch in
``model-deployment.md`` §3.4:

- responses are wrapped in a ``{"data": ..., "code": 200}`` envelope;
- ``/query_result`` takes ``{"task_id_list": [...]}`` (not ``task_ids``);
- status is an integer (0=queued/running, 1=succeeded, 2=failed), not a boolean;
- ``result`` is a JSON *string* listing ``{"file": "/v1/audio?path=..."}`` clips.

The returned ``output`` uses the ``{"status", "audio_urls"}`` shape the platform's
:class:`acemusic.runpod_client.RunPodClient` (``_extract_audio_urls``, US-11.2)
already understands, so remote and local backends are interchangeable.

Run modes:
- Pod / standalone: the image's default CMD runs the API server directly.
- Serverless: override CMD to ``python /app/handler.py``, which starts the RunPod
  worker loop. ``runpod`` is imported lazily there so this module stays importable
  for unit tests without the runpod SDK installed and never starts a server on import.

Remote audio delivery (US-11.x): ACE-Step writes clips to the worker-local server
(``http://localhost:8001/v1/audio?...``), which a remote platform host cannot reach.
When S3 is configured (``ACEMUSIC_S3_BUCKET`` plus the ``ACEMUSIC_S3_*`` settings the
platform already uses), the handler downloads each clip on-worker and re-uploads it to
S3, returning presigned GET URLs the platform can fetch. With no bucket configured it
returns the worker-local URLs unchanged (local / single-host use, where ``localhost``
is reachable). Credentials come from boto3's standard chain (``AWS_ACCESS_KEY_ID`` /
``AWS_SECRET_ACCESS_KEY`` / instance role) — set those in the RunPod template alongside
the ``ACEMUSIC_S3_*`` vars.
"""

from __future__ import annotations

import json
import logging
import math
import mimetypes
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse

import httpx

try:  # boto3 ships in the worker image; optional so this module imports without it.
    import boto3
except ImportError:  # pragma: no cover - exercised only where boto3 is absent
    boto3 = None

logger = logging.getLogger(__name__)

API_BASE_URL = "http://localhost:8001"

# Parsed (scheme, host, port) of the worker-local server. The ACE-Step token is sent
# only to this exact origin — compared on parsed parts, not a string prefix, so a
# userinfo-spoofed URL whose real host differs (e.g. ``http://localhost@evil.example/``,
# which httpx connects to ``evil.example``) cannot slip through and leak the credential.
_LOCAL_ORIGIN = urllib.parse.urlsplit(API_BASE_URL)

# The ACE-Step project (code + uv venv) is installed in the image at build time. The
# API server runs from here so ``uv run`` resolves the project's pyproject.toml + venv.
APP_DIR = "/app/ACE-Step-1.5"

# Model weights live on the RunPod Network Volume and are exposed to ACE-Step via
# HF_HOME, so they load from the mount rather than the image (see model-deployment.md
# §5.3). ``scripts/runpod-setup.py`` writes them to ``models/.cache`` at the volume root.
#
# Where that volume root appears depends on how RunPod runs the image (#799):
# - Pods mount it at the path we choose; the setup script uses ``/workspace``, so the
#   cache is ``/workspace/models/.cache`` (also the image's ``ENV HF_HOME`` default).
# - Serverless endpoints always mount network volumes at ``/runpod-volume``; RunPod's
#   REST v2 docs say custom mount paths are not supported. The same tree is then at
#   ``/runpod-volume/models/.cache``.
POD_MODEL_CACHE = "/workspace/models/.cache"
SERVERLESS_VOLUME_ROOT = "/runpod-volume"
# Cache path relative to the volume root, shared by both run modes.
_VOLUME_CACHE_SUBDIR = "models/.cache"
# Kept for callers and docs that predate the pod/serverless split.
MODEL_CACHE = POD_MODEL_CACHE

# The image builds the weights in (29 Dec 2026): ``ACESTEP_BAKED_MODELS`` (the image sets ``/app/models``) holds
# ``checkpoints`` with every model file, checked at build time. While it is set the serverless worker uses only
# those: HF_HOME becomes ``<baked>/.cache``, so ACE-Step's checkpoints folder links to ``<baked>/checkpoints``, no
# network volume is needed, and one that is attached anyway is ignored. Missing files there fail the job; nothing is
# ever downloaded. Set it to empty in the endpoint's settings to go back to the volume (the rollback, with the volume
# reattached).
BAKED_MODELS_ENV = "ACESTEP_BAKED_MODELS"


def baked_models(env) -> str | None:
    """The folder of weights built into the image, or None when the worker should use a network volume."""
    return (env.get(BAKED_MODELS_ENV) or "").strip() or None


# ACE-Step keeps its model files in ``<project>/checkpoints`` and has no setting to move them
# (``acestep/api/startup_model_init.py``); HF_HOME doesn't cover them. So that folder is linked to
# ``models/checkpoints`` on the volume, next to the cache, where ``scripts/runpod-setup.py`` downloads
# them once. Without the link every cold start downloads several GB to container disk.
CHECKPOINTS_DIR = f"{APP_DIR}/checkpoints"

# Health-check tuning: poll GET /v1/stats once a second while the server loads its models on a cold
# start. The server is started with ACESTEP_NO_INIT=false, so it loads every model before it listens
# at all, and the budget has to cover that load from the volume; it is ACESTEP_STARTUP_TIMEOUT seconds
# (default 480). The image is loaded before the container starts, outside this budget.
_HEALTH_INTERVAL = 1.0
_DEFAULT_STARTUP_TIMEOUT = 480

# The weight files the server loads, relative to the checkpoints folder, checked before it starts. ACE-Step
# downloads any model whose folder is missing or empty (``acestep/api/model_download.py``), which on a
# serverless worker would mean several GB written to the shared volume, possibly by two workers at once.
# ``scripts/runpod-setup.py`` puts these on the volume and checks their sizes; the worker refuses to start
# without them instead.
_SHARED_WEIGHTS = (
    "vae/diffusion_pytorch_model.safetensors",
    "Qwen3-Embedding-0.6B/model.safetensors",
)


def _startup_attempts(raw: str | None) -> int:
    """Health polls for a startup budget of ``raw`` seconds, one poll per ``_HEALTH_INTERVAL``.

    A missing or malformed value falls back to the default, logged, rather than stopping the worker at import.
    """
    try:
        seconds = float(raw) if raw else _DEFAULT_STARTUP_TIMEOUT
    except ValueError:
        seconds = math.nan
    if not math.isfinite(seconds):
        logging.getLogger(__name__).warning(
            "ACESTEP_STARTUP_TIMEOUT=%r is not a number of seconds; using %ss", raw, _DEFAULT_STARTUP_TIMEOUT
        )
        seconds = _DEFAULT_STARTUP_TIMEOUT
    return max(1, int(seconds / _HEALTH_INTERVAL))


_HEALTH_ATTEMPTS = _startup_attempts(os.getenv("ACESTEP_STARTUP_TIMEOUT"))

# Result-poll tuning: generation can take minutes on larger models / cold caches.
_POLL_INTERVAL = 1.0
_POLL_TIMEOUT = 600.0
# Each /query_result request may take this long. The server can be slow to answer while it works (a busy
# event loop), so a request that times out counts as "still working" and is retried until _POLL_TIMEOUT.
_POLL_REQUEST_TIMEOUT = 10.0

# ACE-Step integer status → platform status vocabulary.
_STATUS_MAP = {0: "pending", 1: "completed", 2: "failed"}

# Subprocess handle for the ACE-Step API server, started lazily on first request and
# reused across warm invocations of the same worker.
api_process: subprocess.Popen | None = None


def resolve_model_cache(env: dict[str, str]) -> str:
    """Pick the HF_HOME the ACE-Step server should load weights from.

    An HF_HOME set to anything other than the image default is an explicit choice
    (endpoint env vars or template) and wins. Otherwise, if the serverless volume mount
    exists, use the cache on it; the image's ``ENV HF_HOME`` points under
    ``/workspace``, which on a serverless worker is just container disk, so the weights
    would be missing or re-downloaded on every cold start. Pods fall back to the
    ``/workspace`` cache.

    The pod path itself can't be told apart from the image ``ENV``, so an HF_HOME of
    exactly ``/workspace/models/.cache`` is treated as unset: on a serverless worker it
    is replaced by the ``/runpod-volume`` cache.
    """
    baked = baked_models(env)
    if baked:
        if os.path.isdir(SERVERLESS_VOLUME_ROOT):
            logger.info(
                "Using the weights built into the image at %s; ignoring the volume at %s", baked, SERVERLESS_VOLUME_ROOT
            )
        return os.path.join(baked, ".cache")
    preset = env.get("HF_HOME")
    if preset and preset != POD_MODEL_CACHE:
        return preset
    if os.path.isdir(SERVERLESS_VOLUME_ROOT):
        return f"{SERVERLESS_VOLUME_ROOT}/{_VOLUME_CACHE_SUBDIR}"
    return POD_MODEL_CACHE


def link_checkpoints(model_cache: str, link: str = CHECKPOINTS_DIR) -> str:
    """Point ACE-Step's checkpoints folder at ``models/checkpoints`` beside ``model_cache`` and return that target.

    Idempotent across warm invocations. Anything already in a real folder there (files shipped with the code) is
    merged across, folder by folder, never overwriting a file the volume holds, then the folder is replaced by the
    link. A failure here (a read-only or missing volume) raises, so the worker reports it instead of downloading the
    models to container disk. Two workers racing on one volume can fail one of them the same way; its retry finds the
    link in place.

    A cache set inside ACE-Step's own folder (``HF_HOME`` under ``link``, by its written path or through a symlinked
    folder) can't be linked: the target is the folder itself or lies within it, and replacing the folder would delete
    it. That raises too, since the worker would otherwise download several GB to container disk on every cold start.
    """
    target = os.path.join(os.path.dirname(model_cache), "checkpoints")
    # Warm worker: already linked. Checked first, because the link itself resolves to the target.
    if os.path.islink(link) and os.readlink(link) == target:
        return target
    if _same_or_inside(target, link):
        raise OSError(
            f"HF_HOME {model_cache!r} is inside {link!r}; point it at the volume so the models persist between starts"
        )
    os.makedirs(target, exist_ok=True)
    if os.path.islink(link):
        os.unlink(link)
    elif os.path.isdir(link):
        _merge_without_overwriting(link, target)
        shutil.rmtree(link)
    os.symlink(target, link)
    return target


def _same_or_inside(target: str, link: str) -> bool:
    """Whether ``target`` is ``link`` or lies within it, by its written path or through symlinked folders.

    Only the parents are resolved: ``link`` is normally already a symlink to the volume, and resolving it would make
    every correctly linked folder look like its own target.
    """

    def parent_resolved(path: str) -> str:
        path = os.path.abspath(path)
        return os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))

    pairs = [
        (os.path.normpath(os.path.abspath(target)), os.path.normpath(os.path.abspath(link))),
        (parent_resolved(target), parent_resolved(link)),
    ]
    if not os.path.islink(link):
        # A real folder can be resolved in full without mistaking a correct link for its target.
        pairs.append((os.path.realpath(target), os.path.realpath(link)))
    for t, k in pairs:
        if t == k or t.startswith(k + os.sep):
            return True
    return False


def _merge_without_overwriting(source: str, destination: str) -> None:
    """Move what ``source`` holds into ``destination``, recursing into folders both have; existing files win."""
    for name in os.listdir(source):
        src = os.path.join(source, name)
        dst = os.path.join(destination, name)
        if not os.path.lexists(dst):
            shutil.move(src, dst)
        elif os.path.isdir(src) and os.path.isdir(dst) and not os.path.islink(dst):
            _merge_without_overwriting(src, dst)
        elif os.path.isdir(src) != os.path.isdir(dst):
            logger.warning("Not merging %s: the volume holds %s as a different kind of entry", src, dst)


def require_model_volume(env) -> None:
    """Refuse to start a serverless worker that has no network volume to keep its models on.

    Without the volume, ``resolve_model_cache`` falls back to ``/workspace``, which on a serverless worker is container
    disk, so ACE-Step would download several GB again on every cold start, billed each time. An ``HF_HOME`` set to
    anything but the image default is an explicit choice and is trusted. This runs only in the serverless handler; a
    pod runs the plain server and never comes here. With the weights built into the image there's nothing to keep.
    """
    if baked_models(env):
        return
    preset = env.get("HF_HOME")
    if preset and preset != POD_MODEL_CACHE:
        return
    if not os.path.isdir(SERVERLESS_VOLUME_ROOT):
        raise OSError(
            f"no network volume is mounted at {SERVERLESS_VOLUME_ROOT}; attach the endpoint's volume, or the models "
            "download again on every cold start"
        )


_FALSE_WORDS = {"0", "false", "no", "n", "off"}


def _model_name(env, key: str) -> str:
    """A model setting as the folder name ACE-Step loads: blank is none, and a path is reduced to its last folder.

    ``acestep-5Hz-lm-1.7B/`` and ``/x/acestep-5Hz-lm-1.7B`` both name ``acestep-5Hz-lm-1.7B``.
    """
    return os.path.basename((env.get(key) or "").strip().rstrip("/"))


def _expected_lm(env) -> str:
    """The language model the server should load, or ``""`` when none is expected.

    One is expected when ``ACESTEP_LM_MODEL_PATH`` names it, unless ``ACESTEP_INIT_LLM`` turns the language model off
    (ACE-Step's own switch, ``acestep/api/startup_llm_init.py``; an endpoint may set it false on a small GPU).
    """
    if (env.get("ACESTEP_INIT_LLM") or "").strip().lower() in _FALSE_WORDS:
        return ""
    return _model_name(env, "ACESTEP_LM_MODEL_PATH")


def required_weight_files(env) -> list[str]:
    """The weight files the server will load, relative to the checkpoints folder.

    The shared files, every DiT slot it is started with (``ACESTEP_CONFIG_PATH``, ACE-Step's default being the turbo
    model, then ``ACESTEP_CONFIG_PATH2`` and ``_PATH3`` when set) and the language model when one is expected. ACE-Step
    downloads any of these that is missing at start-up, so each one must be here.
    """
    files = list(_SHARED_WEIGHTS)
    files.append(f"{_model_name(env, 'ACESTEP_CONFIG_PATH') or 'acestep-v15-turbo'}/model.safetensors")
    for key in ("ACESTEP_CONFIG_PATH2", "ACESTEP_CONFIG_PATH3"):
        extra = _model_name(env, key)
        if extra:
            files.append(f"{extra}/model.safetensors")
    lm = _expected_lm(env)
    if lm:
        files.append(f"{lm}/model.safetensors")
    return files


def _nonempty_file(path: str) -> bool:
    return os.path.isfile(path) and os.path.getsize(path) > 0


def _weights_present(checkpoints: str, name: str) -> bool:
    """Whether ``name`` (``<model>/model.safetensors``) is on the volume, whole or as shards.

    Larger models (the 4B language model) ship ``model.safetensors.index.json`` and the shards it lists instead of one
    file; every listed shard must be there and non-empty.
    """
    path = os.path.join(checkpoints, name)
    if _nonempty_file(path):
        return True
    try:
        with open(f"{path}.index.json", encoding="utf-8") as index:
            shards = set(json.load(index)["weight_map"].values())
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False
    folder = os.path.dirname(path)
    return bool(shards) and all(_nonempty_file(os.path.join(folder, str(shard))) for shard in shards)


def require_model_weights(checkpoints: str, env) -> None:
    """Refuse to start the server unless every weight file it loads is already in ``checkpoints``.

    A missing or empty file would make ACE-Step download it onto the shared volume at start-up. Raises
    :class:`HandlerError` naming each one, so the job fails with the fix instead of a long, billed download.

    Also refuses a language model left to chance: with the language model on and ``ACESTEP_LM_MODEL_PATH`` unset,
    ACE-Step picks one for the GPU itself, which this check can't know, and downloads it if it isn't there.
    """
    if not _expected_lm(env) and (env.get("ACESTEP_INIT_LLM") or "").strip().lower() not in _FALSE_WORDS:
        raise HandlerError(
            "ACESTEP_LM_MODEL_PATH is not set: set it to the language model on the volume, "
            "or set ACESTEP_INIT_LLM=false to run without one"
        )
    missing = [name for name in required_weight_files(env) if not _weights_present(checkpoints, name)]
    if missing and baked_models(env):
        raise HandlerError(
            f"model weights missing from the image at {checkpoints}: {', '.join(missing)}; this image was built "
            "without them (check docker/weights-manifest.json covers the models the endpoint is set to load)"
        )
    if missing:
        raise HandlerError(
            f"model weights missing on the volume: {', '.join(missing)}; run scripts/runpod-setup.py to download them"
        )


def _check_models_loaded(env) -> None:
    """Confirm, from the server's ``GET /health``, that the models it was started with are loaded.

    With ``ACESTEP_NO_INIT=false`` the server loads everything before it answers, so its first answer is final.
    The main model failing stops the server outright, but a language model that fails to load is only a warning in
    ACE-Step (``acestep/api/startup_llm_init.py``), and songs would then quietly come out without it. Raises
    :class:`HandlerError` when either is not loaded.
    """
    response = httpx.get(f"{API_BASE_URL}/health", headers=_local_headers(), timeout=5.0)
    response.raise_for_status()
    try:
        health = response.json().get("data") or {}
        if not isinstance(health, dict):
            raise TypeError(type(health).__name__)
    except (ValueError, AttributeError, TypeError) as exc:
        raise HandlerError(f"ACE-Step API server failed to start: unreadable /health answer ({exc})") from exc
    if not health.get("models_initialized"):
        raise HandlerError("ACE-Step API server failed to start: it answered, but reports its model is not loaded")
    lm = _expected_lm(env)
    if lm:
        loaded_lm = str(health.get("loaded_lm_model") or "")
        if not health.get("llm_initialized") or os.path.basename(loaded_lm.strip().rstrip("/")) != lm:
            raise HandlerError(
                f"ACE-Step API server failed to start: the language model {lm} is not loaded"
                f" (it reports {loaded_lm or 'none'})"
            )


class HandlerError(Exception):
    """Raised when the handler cannot fulfil a request (mapped to a failed output)."""


def _api_key() -> str | None:
    """The ACE-Step API key the server is started with, or ``None`` when there is none.

    An empty value counts as none. ACE-Step turns its auth on for any key that is not
    ``None`` (``acestep/api/http/auth.py``), so an empty string would make it demand an
    ``Authorization`` header that matches nothing the handler could know to send.

    Raises :class:`HandlerError` for a key that isn't ASCII: it can't be sent in an HTTP
    header (httpx raises ``UnicodeEncodeError``), so the job fails with the reason instead
    of the worker crashing on its first request.
    """
    key = os.getenv("ACESTEP_API_KEY") or None
    if key is not None and not key.isascii():
        raise HandlerError("ACESTEP_API_KEY must contain only ASCII characters")
    return key


def _local_headers() -> dict[str, str]:
    """Headers for a request to the worker-local ACE-Step server: the bearer token when a key is set."""
    key = _api_key()
    return {"Authorization": f"Bearer {key}"} if key else {}


def _server_env() -> dict[str, str]:
    """The environment the ACE-Step server is spawned with.

    The key is passed on only when it has a value; otherwise it is removed, so the server
    runs without auth rather than with an empty key nobody can match. The server binds
    127.0.0.1 inside the worker container (ACE-Step's default host), so only this handler
    reaches it either way.
    """
    env = os.environ.copy()
    key = _api_key()
    if key:
        env["ACESTEP_API_KEY"] = key
    else:
        env.pop("ACESTEP_API_KEY", None)
    # Point HF_HOME at the volume cache for this run mode (pod vs serverless) so
    # weights come from the mount, not the image; an explicit override still wins.
    env["HF_HOME"] = resolve_model_cache(env)
    if baked_models(env):
        # Everything the server loads is in the image, checked before it starts: anything it would still fetch from
        # Hugging Face must fail loudly instead of downloading at every cold start.
        env["HF_HUB_OFFLINE"] = "1"
    # Load every model before the server listens. ACE-Step's default loads them on the first request instead,
    # inside its event loop, so the server stops answering for the whole load and the handler's polls time out
    # (25 Dec: a first song failed after 33 s). Loading first also makes the health check below mean "ready".
    env["ACESTEP_NO_INIT"] = "false"
    return env


def _stop_api_server() -> None:
    """Stop the ACE-Step server process, if any, so the next job starts a fresh one."""
    global api_process
    process, api_process = api_process, None
    if process is None or process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


#: The ACE-Step server's own output never reaches the worker's log: it goes to a file in the container's temp folder.
#: ACE-Step logs every song's caption and lyrics at INFO (acestep/inference.py, ``generate_music``), and a worker's
#: log (RunPod's, Modal's) outlives the job and is read outside it. ``ACESTEP_SERVER_OUTPUT`` may name another file,
#: but only inside the temp folder, which the container alone holds: anything else (a network volume at
#: /runpod-volume or /workspace, which outlives the worker) is ignored for the default.
SERVER_OUTPUT_ENV = "ACESTEP_SERVER_OUTPUT"
DEFAULT_SERVER_OUTPUT = os.path.join(tempfile.gettempdir(), "acestep-server.log")
SERVER_COMMAND = ["uv", "run", "acestep-api"]


def server_output_path(env) -> str:
    """Where the server's output goes: ``ACESTEP_SERVER_OUTPUT`` if it is an absolute path inside the temp folder
    (links resolved), else the default."""
    asked = (env.get(SERVER_OUTPUT_ENV) or "").strip()
    if not asked:
        return DEFAULT_SERVER_OUTPUT
    temp = os.path.realpath(tempfile.gettempdir())
    path = os.path.realpath(asked)
    if not os.path.isabs(asked) or os.path.commonpath([temp, path]) != temp or path == temp:
        logger.warning("Ignoring %s=%s: the server's output stays in %s", SERVER_OUTPUT_ENV, asked, temp)
        return DEFAULT_SERVER_OUTPUT
    return path


#: How much of the server's output a failed start shows on stderr.
_START_FAILURE_TAIL_LINES = 40
_START_FAILURE_TAIL_BYTES = 8000


def _start_server_process(env: dict[str, str]) -> subprocess.Popen:
    """``uv run acestep-api``, its output (stdout and stderr) to :func:`server_output_path`.

    The file starts empty with each server, so until the server has answered its start-up check it holds nothing but
    that server's start-up: no request has been sent to it yet.
    """
    with open(server_output_path(os.environ), "wb") as output:  # the server keeps its own copy of the handle
        return subprocess.Popen(SERVER_COMMAND, cwd=APP_DIR, env=env, stdout=output, stderr=subprocess.STDOUT)


def _print_start_failure_tail() -> None:
    """Show why a server just started failed its start-up check: the tail of its output, on stderr.

    Called only for a server started by the same call, before any request was sent to it, so the output holds
    start-up messages and no user's prompt or lyrics (see :func:`_start_server_process`).
    """
    path = server_output_path(os.environ)
    try:
        with open(path, "rb") as output:
            output.seek(0, os.SEEK_END)
            output.seek(max(0, output.tell() - _START_FAILURE_TAIL_BYTES))
            text = output.read().decode("utf-8", "replace")
    except OSError as exc:
        sys.stderr.write(f"ACE-Step server output unreadable at {path}: {type(exc).__name__}\n")
        return
    lines = text.splitlines()[-_START_FAILURE_TAIL_LINES:]
    sys.stderr.write(
        f"ACE-Step server failed its start-up check; the last {len(lines)} lines of {path}:\n"
        + "".join(f"  {line}\n" for line in lines)
    )
    sys.stderr.flush()


def start_api_server() -> bool:
    """Start the ACE-Step API server subprocess if needed and wait until it is healthy.

    Spawns ``uv run acestep-api`` from the installed project dir (``APP_DIR``) so the
    venv resolves, with ``HF_HOME`` set by :func:`resolve_model_cache` so weights load
    from the Network Volume mount. Polls ``GET /v1/stats`` with the same key the server
    was started with until it answers 200. Returns ``True`` once healthy, ``False`` if the
    server never came up within the health-check budget. Reuses an already-running
    process across warm invocations.

    Raises :class:`HandlerError` at once, rather than waiting out the budget, when the
    server refuses the handler's key (401/403) or its process has exited: neither gets
    better by waiting.
    """
    global api_process
    env = _server_env()
    started_now = api_process is None or api_process.poll() is not None
    if started_now:
        checkpoints = link_checkpoints(env["HF_HOME"])
        require_model_weights(checkpoints, env)
        logger.info(
            "Starting ACE-Step API server with HF_HOME=%s, checkpoints at %s, API key %s",
            env["HF_HOME"],
            checkpoints,
            "set" if "ACESTEP_API_KEY" in env else "not set",
        )
        api_process = _start_server_process(env)

    try:
        healthy = _wait_until_healthy(env)
    except HandlerError:
        if started_now:
            _print_start_failure_tail()
        raise
    if not healthy and started_now:
        _print_start_failure_tail()
    return healthy


def _wait_until_healthy(env: dict[str, str]) -> bool:
    """Poll the server until it answers with its models loaded (True), or the start-up budget runs out (False).

    Raises :class:`HandlerError` at once for what waiting can't fix: a refused key, an exited process, missing models.
    """
    # Bounded by wall time as well as by attempts: each probe can take up to its own 2 s timeout on top of the pause.
    deadline = time.monotonic() + _HEALTH_ATTEMPTS * _HEALTH_INTERVAL
    for _ in range(_HEALTH_ATTEMPTS):
        try:
            response = httpx.get(f"{API_BASE_URL}/v1/stats", headers=_local_headers(), timeout=2.0)
            if response.status_code == 200:
                try:
                    _check_models_loaded(env)
                except HandlerError:
                    # Don't leave a server without its models for the next job to reuse: it would fail the same way
                    # every time. Stopped, the next job starts a fresh one and loads again.
                    _stop_api_server()
                    raise
                return True
            if response.status_code in (401, 403):
                raise HandlerError(
                    f"ACE-Step API server failed to start: it refused the handler's API key "
                    f"(HTTP {response.status_code} on /v1/stats)"
                )
        except httpx.HTTPError:
            pass
        exit_code = api_process.poll()
        if exit_code is not None:
            raise HandlerError(
                f"ACE-Step API server failed to start: the server process exited with code {exit_code}"
                f" (its output is in {server_output_path(os.environ)} on the worker)"
            )
        if time.monotonic() >= deadline:
            break
        time.sleep(_HEALTH_INTERVAL)
    return False


def handler(event: dict) -> dict:
    """Proxy a RunPod serverless event to the ACE-Step API and return audio URLs.

    Returns the platform-facing output shape:
        {"status": "completed", "audio_urls": [...]}                  on success
        {"status": "failed", "error": "...", "audio_urls": []}        on any failure

    A stems or MIDI job (``"worker_task": "stems" | "midi"``) runs :func:`run_extraction` instead and never starts
    the ACE-Step server.
    """
    try:
        out = _handle(event)
    except Exception as exc:  # noqa: BLE001 - else RunPod's SDK logs the exception's text and traceback on its log
        out = _failure(f"Worker error ({type(exc).__name__}): {exc}")
    if out.get("status") == "failed":
        # One line on the worker's own log per failed job: our job id and a fixed reason. That log is RunPod's or
        # Modal's, so it never carries the engine's own error text, which a future engine could fill with a lyric.
        # The full text goes back to our API (Job.error_detail) and stays in the engine's file (server_output_path).
        logger.error("Job %s failed on the worker: %s", (event or {}).get("id"), log_reason(out.get("error")))
    return out


# The fixed reasons the worker's log may show, by the start of the failure text this module writes. Anything else,
# above all an engine's own error, is "engine error" (or "out of GPU memory" when it says so).
_LOG_REASONS = (
    (("ACE-Step API server failed to start", "ACESTEP_API_KEY"), "start-up"),
    (("ACE-Step generation timed out",), "timeout"),
    (("ACE-Step finished without an audio file",), "no audio"),
    (
        (
            "Failed to deliver",
            "Serverless audio delivery requires",
            "ACEMUSIC_S3_BUCKET is set",
            "Stems and MIDI need ACEMUSIC_S3_BUCKET",
        ),
        "delivery",
    ),
    (("The source audio", "Couldn't download the source audio"), "source audio download"),
    (("Worker error (",), "worker error"),
    (("Unknown worker task", "bpm must", "stem_urls must", "A stems job needs", "A midi job needs"), "bad request"),
)
_OUT_OF_MEMORY = re.compile(r"\bOOM\b|out of memory", re.IGNORECASE)


def log_reason(error: object) -> str:
    """The fixed reason the worker's log shows for a failure: never any of the failure's own text."""
    text = str(error or "")
    for prefixes, reason in _LOG_REASONS:
        if text.startswith(prefixes):
            return reason
    if _OUT_OF_MEMORY.search(text):
        return "out of GPU memory"
    return "engine error"


def _handle(event: dict) -> dict:
    """:func:`handler`'s work: an extraction job, or a song or edit through the ACE-Step server."""
    input_data = (event or {}).get("input") or {}
    if "worker_task" in input_data:
        return run_extraction(input_data, (event or {}).get("id"))
    try:
        require_model_volume(os.environ)
        started = start_api_server()
    except HandlerError as exc:
        logger.error("%s", exc)
        return _failure(str(exc))
    except OSError as exc:
        # Linking the checkpoints onto the volume failed (missing or read-only mount).
        logger.exception("Could not prepare the model folder on the volume")
        return _failure(f"ACE-Step API server failed to start: model folder on the volume unusable ({exc})")
    if not started:
        return _failure("ACE-Step API server failed to start")

    source_dir = None
    try:
        input_data, source_dir = _fetch_source_audio(input_data)
        input_data = _write_lyrics_if_asked(input_data)
        task_id = _submit_task(input_data)
        return _poll_until_complete(task_id)
    except HandlerError as exc:
        return _failure(str(exc))
    except httpx.HTTPError as exc:
        return _failure(f"ACE-Step request failed: {exc}")
    finally:
        if source_dir:
            shutil.rmtree(source_dir, ignore_errors=True)


# An editing job (extend, cover, repaint...) names its source song, and a mashup its second song, by a short-lived
# presigned link the platform made: the API host's own paths mean nothing on this worker. Each link is downloaded
# into the system temp folder (the engine accepts paths there) and replaced by the path the engine reads.
_SOURCE_AUDIO_FIELDS = {"src_audio_url": "src_audio_path", "reference_audio_url": "reference_audio_path"}
_SOURCE_AUDIO_MAX_BYTES = 200 * 1024 * 1024
_SOURCE_AUDIO_TIMEOUT = 120.0


def _fetch_source_audio(input_data: dict) -> tuple[dict, str | None]:
    """Download any ``*_audio_url`` source into a temp folder; return the input with paths, and the folder to remove."""
    wanted = {field: url for field, url in input_data.items() if field in _SOURCE_AUDIO_FIELDS and url}
    if not wanted:
        return input_data, None
    task_input = {key: value for key, value in input_data.items() if key not in _SOURCE_AUDIO_FIELDS}
    folder = tempfile.mkdtemp(prefix="source-audio-")
    try:
        for field, url in wanted.items():
            task_input[_SOURCE_AUDIO_FIELDS[field]] = _download_source(str(url), folder, field)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return task_input, folder


def _source_audio_host() -> str:
    """The one host source links may point at: the staging bucket's, from the worker's ``ACEMUSIC_S3_ENDPOINT_URL``."""
    endpoint = os.getenv("ACEMUSIC_S3_ENDPOINT_URL") or ""
    return (urllib.parse.urlsplit(endpoint).hostname or "").lower()


def _download_source(url: str, folder: str, field: str) -> str:
    """Fetch one presigned source link to ``folder``. HTTPS only, no credentials sent, capped in size."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        raise HandlerError(f"The source audio link ({field}) must be an https link")
    allowed = _source_audio_host()
    if not allowed:
        raise HandlerError(
            "Source audio links need ACEMUSIC_S3_ENDPOINT_URL set on the worker, to know the bucket's host"
        )
    # Only the staging bucket's own host: a link anywhere else is refused, so the worker never fetches from an
    # address the platform didn't stage (path-style links, so the host is exactly the endpoint's).
    if (parts.hostname or "").lower() != allowed or parts.port not in (None, 443) or parts.username or parts.password:
        raise HandlerError(f"The source audio link ({field}) is not on the staging bucket's host")
    path = os.path.join(folder, f"{field.removesuffix('_url')}{_audio_ext(url)}")
    size = 0
    try:
        with httpx.stream("GET", url, timeout=_SOURCE_AUDIO_TIMEOUT, follow_redirects=False) as response:
            if response.status_code != 200:
                raise HandlerError(f"Couldn't download the source audio ({field}): HTTP {response.status_code}")
            with open(path, "wb") as out:
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > _SOURCE_AUDIO_MAX_BYTES:
                        raise HandlerError(f"The source audio ({field}) is larger than the worker accepts")
                    out.write(chunk)
    except httpx.HTTPError as exc:
        # The link is presigned: its query string is a credential, so the error names the field, not the link.
        raise HandlerError(f"Couldn't download the source audio ({field}): {type(exc).__name__}") from None
    if size == 0:
        raise HandlerError(f"The source audio ({field}) was empty")
    return path


# Stems and MIDI run ``extract.py`` (beside this file) as a separate program, with this same Python: the image
# installs demucs and basic-pitch into it. A separate program frees the GPU when each job ends.
EXTRACT_PYTHON = os.getenv("ACEMUSIC_EXTRACT_PYTHON") or sys.executable
EXTRACT_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "extract.py")
EXTRACTION_TASKS = ("stems", "midi")
STEM_LABELS = ("drums", "bass", "other", "vocals")
_EXTRACT_OUTPUTS = {"stems": STEM_LABELS, "midi": ("melody", "chords", "drums", "bass")}
# Separation of a long song on a cold worker, plus MIDI after it, stays well inside this.
_EXTRACT_TIMEOUT = 900.0
_EXTRACT_ERROR_CHARS = 300


def run_extraction(input_data: dict, job_id: object) -> dict:
    """Run a stems or MIDI job and return presigned links to its files.

    Input: ``worker_task`` ("stems" or "midi"), ``src_audio_url`` (the song, staged by the platform), and for MIDI
    an optional ``bpm`` and ``stem_urls`` ({drums, bass, other, vocals}: stems already made for the song, so it
    isn't separated again).

    Output: ``{"status": "completed", "files": {label: link}, "audio_urls": [links]}``, or the usual failure. A MIDI
    job that separates first keeps none of those stems: only the MIDI files come back.
    """
    task = input_data.get("worker_task")
    if task not in EXTRACTION_TASKS:
        return _failure(f"Unknown worker task: {str(task)[:40]!r}")
    folder = tempfile.mkdtemp(prefix=f"{task}-")
    try:
        args = _extraction_args(task, input_data, folder)
        files = _run_extract(task, args, os.path.join(folder, "out"))
        links = _deliver_files(files, _job_key(job_id))
        return {"status": "completed", "files": links, "audio_urls": list(links.values())}
    except HandlerError as exc:
        return _failure(str(exc))
    except OSError as exc:
        logger.exception("%s job failed on the worker's disk", task)
        return _failure(f"{task.capitalize()} failed on the worker's disk: {type(exc).__name__}")
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def _extraction_args(task: str, input_data: dict, folder: str) -> list[str]:
    url = input_data.get("src_audio_url")
    if not url:
        raise HandlerError(f"A {task} job needs src_audio_url")
    source = _download_source(str(url), folder, "src_audio_url")
    args = [EXTRACT_PYTHON, EXTRACT_SCRIPT, task, "--source", source, "--out", os.path.join(folder, "out")]
    if task != "midi":
        return args
    bpm = input_data.get("bpm")
    if bpm is not None:
        try:
            bpm = float(bpm)
        except (TypeError, ValueError):
            raise HandlerError("bpm must be a number") from None
        if not math.isfinite(bpm):
            raise HandlerError("bpm must be a number")
        args += ["--bpm", str(bpm)]
    stem_urls = input_data.get("stem_urls")
    if stem_urls:
        if not isinstance(stem_urls, dict) or set(stem_urls) != set(STEM_LABELS):
            raise HandlerError(f"stem_urls must name exactly: {', '.join(STEM_LABELS)}")
        stems_dir = os.path.join(folder, "stems")
        os.mkdir(stems_dir)
        for label in STEM_LABELS:
            downloaded = _download_source(str(stem_urls[label]), folder, f"stem_{label}_url")
            os.replace(downloaded, os.path.join(stems_dir, f"{label}.wav"))
        args += ["--stems-dir", stems_dir]
    return args


def _run_extract(task: str, args: list[str], out_dir: str) -> dict[str, str]:
    """Run extract.py; return label -> file path, each checked to be one of the task's files inside ``out_dir``."""
    try:
        done = subprocess.run(args, capture_output=True, text=True, timeout=_EXTRACT_TIMEOUT, check=False)
    except subprocess.TimeoutExpired:
        raise HandlerError(f"{task.capitalize()} took longer than {int(_EXTRACT_TIMEOUT)} s and was stopped") from None
    except OSError as exc:
        raise HandlerError(f"Couldn't start the {task} program: {exc}") from None
    if done.returncode != 0:
        lines = [line for line in (done.stderr or "").splitlines() if line.strip()]
        reason = lines[-1][:_EXTRACT_ERROR_CHARS] if lines else f"exit code {done.returncode}"
        logger.error("%s failed:\n%s", task, done.stderr)
        raise HandlerError(f"{task.capitalize()} failed: {reason}")
    try:
        files = json.loads((done.stdout or "").strip().splitlines()[-1])["files"]
    except (IndexError, KeyError, TypeError, ValueError):
        raise HandlerError(f"The {task} program gave no file list") from None
    out_root = os.path.realpath(out_dir)
    checked: dict[str, str] = {}
    for label in _EXTRACT_OUTPUTS[task]:
        path = files.get(label) if isinstance(files, dict) else None
        if path is None:
            continue
        real = os.path.realpath(str(path))
        if os.path.dirname(real) != out_root or not os.path.isfile(real):
            raise HandlerError(f"The {task} program named a file outside its output folder")
        checked[label] = real
    if not checked:
        raise HandlerError(f"The {task} program produced no files")
    if task == "stems" and set(checked) != set(STEM_LABELS):
        raise HandlerError(f"Separation produced only: {', '.join(checked)}")
    return checked


def _job_key(job_id: object) -> str:
    """A storage-safe folder name for the job's files: RunPod's job id when it is plain, else a fresh one."""
    text = str(job_id or "")
    if text and len(text) <= 100 and all(ch.isalnum() or ch in "-_" for ch in text):
        return text
    return os.urandom(12).hex()


def _deliver_files(files: dict[str, str], job_key: str) -> dict[str, str]:
    """Upload each file to the staging bucket and return label -> presigned link (the bucket is required)."""
    if not os.getenv("ACEMUSIC_S3_BUCKET"):
        raise HandlerError("Stems and MIDI need ACEMUSIC_S3_BUCKET set on the worker to return their files")
    if boto3 is None:
        raise HandlerError("ACEMUSIC_S3_BUCKET is set but boto3 is not installed")
    links: dict[str, str] = {}
    try:
        client, bucket, prefix, expiry = _s3_target()
        for label, path in files.items():
            ext = os.path.splitext(path)[1]
            key = "/".join(part for part in (prefix, "runpod", job_key, f"{label}{ext}") if part)
            with open(path, "rb") as body:
                client.put_object(Bucket=bucket, Key=key, Body=body, ContentType=_content_type(ext))
            links[label] = client.generate_presigned_url(
                "get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=expiry
            )
    except Exception as exc:  # noqa: BLE001 - any upload failure means undeliverable files
        raise HandlerError(f"Failed to deliver the files to S3: {type(exc).__name__}") from exc
    return links


# create_sample runs ACE-Step's language model in the request, so it answers only when the
# lyrics are written: give it far longer than a status poll.
_CREATE_SAMPLE_TIMEOUT = 300.0

# Added to the description for the one retry when the first lyrics have no words to sing.
# Kept in step with acemusic.engine_request.VOCAL_HINT (this image does not ship acemusic).
_VOCAL_HINT = "A song with sung vocals and full lyrics: verses and a chorus."


def _has_sung_words(lyrics: object) -> bool:
    """True when ``lyrics`` holds a line to sing, not only ``[section]`` or ``(direction)`` lines.

    For a piano or ambient description the language model can answer with section tags
    alone ("[Piano Intro]", "[Instrumental Section]"), which makes an instrumental song.
    """
    if not isinstance(lyrics, str):
        return False
    for line in lyrics.splitlines():
        text = line.strip()
        if not text:
            continue
        if (text.startswith("[") and text.endswith("]")) or (text.startswith("(") and text.endswith(")")):
            continue
        return True
    return False


def _create_sample_lyrics(query: str, task_input: dict) -> tuple[object, object]:
    """Ask ``/v1/create_sample`` for lyrics; return (lyrics, error) as the answer gives them."""
    body = {"query": query, "instrumental": False}
    for field, sample_field in (("vocal_language", "vocal_language"), ("lm_temperature", "temperature")):
        if task_input.get(field) is not None:
            body[sample_field] = task_input[field]
    response = httpx.post(
        f"{API_BASE_URL}/v1/create_sample", json=body, headers=_local_headers(), timeout=_CREATE_SAMPLE_TIMEOUT
    )
    response.raise_for_status()
    try:
        outer = response.json()
    except ValueError as exc:
        raise HandlerError("ACE-Step could not write lyrics: unreadable create_sample answer") from exc
    data = outer.get("data") if isinstance(outer, dict) else None
    lyrics = data.get("lyrics") if isinstance(data, dict) else None
    error = outer.get("error") if isinstance(outer, dict) else None
    return lyrics, error


def _write_lyrics_if_asked(input_data: dict) -> dict:
    """Write lyrics first when the platform asks (``write_lyrics``), keeping the song's length.

    The platform (acemusic.engine_request) sets ``write_lyrics`` for a song with vocals and
    no lyrics. ACE-Step's own sample mode would also choose the song's length (up to 600 s),
    so the lyrics come from ``/v1/create_sample`` and the song is then made with the length
    the platform sent. Lyrics with no words to sing are asked for once more with a vocal
    hint; if they still have none, the job fails: a song asked to have vocals must not
    quietly come out instrumental (a failed job is refunded).
    """
    if not input_data.get("write_lyrics"):
        return input_data
    task_input = {key: value for key, value in input_data.items() if key != "write_lyrics"}
    prompt = str(task_input.get("prompt") or "").strip()
    lyrics, error = _create_sample_lyrics(prompt, task_input)
    if not _has_sung_words(lyrics):
        logger.warning("create_sample wrote no words to sing; asking once more with a vocal hint")
        hinted = f"{prompt.rstrip('.')}. {_VOCAL_HINT}" if prompt else _VOCAL_HINT
        lyrics, error = _create_sample_lyrics(hinted, task_input)
    if not _has_sung_words(lyrics):
        if isinstance(lyrics, str) and lyrics.strip():
            reason = "it wrote only section tags, no words to sing"
        else:
            reason = error or "no lyrics returned"
        raise HandlerError(f"ACE-Step could not write lyrics: {reason}")
    task_input["lyrics"] = lyrics
    return task_input


def _submit_task(input_data: dict) -> str:
    """POST /release_task and return the task id, unwrapping the data envelope."""
    response = httpx.post(f"{API_BASE_URL}/release_task", json=input_data, headers=_local_headers(), timeout=30.0)
    response.raise_for_status()
    outer = response.json()
    data = outer.get("data", outer)
    task_id = data.get("task_id") or data.get("id")
    if not task_id:
        raise HandlerError(f"No task_id in release_task response: {outer}")
    return task_id


def _poll_until_complete(task_id: str) -> dict:
    """Poll POST /query_result until the task reaches a terminal state or times out."""
    deadline = time.monotonic() + _POLL_TIMEOUT
    while True:
        try:
            response = httpx.post(
                f"{API_BASE_URL}/query_result",
                json={"task_id_list": [task_id]},
                headers=_local_headers(),
                timeout=_POLL_REQUEST_TIMEOUT,
            )
        except httpx.ReadTimeout:
            # The server took the request but is too busy to answer yet: still working, not failed.
            if time.monotonic() >= deadline:
                return _failure("ACE-Step generation timed out")
            logger.info("ACE-Step slow to answer /query_result; still waiting for task %s", task_id)
            continue
        response.raise_for_status()
        items = response.json().get("data", [])
        item = items[0] if isinstance(items, list) and items else {}

        raw_status = item.get("status", 0)
        status = _STATUS_MAP.get(raw_status, "pending") if isinstance(raw_status, int) else raw_status

        if status == "completed":
            clip_urls = _extract_audio_urls(item)
            if not clip_urls:
                # ACE-Step marks a task succeeded even when it couldn't write the audio
                # file (it logs "Failed to save audio file" and reports an empty path),
                # so a finished task with no file is a failed song, not a finished one.
                return _failure(
                    "ACE-Step finished without an audio file: saving the audio failed "
                    f"(see 'Failed to save audio file' in {server_output_path(os.environ)} on the worker)"
                )
            urls = _deliver_audio(clip_urls, task_id)
            return {"status": "completed", "audio_urls": urls}
        if status == "failed":
            return _failure(item.get("error") or "ACE-Step generation failed")
        if time.monotonic() >= deadline:
            return _failure("ACE-Step generation timed out")
        time.sleep(_POLL_INTERVAL)


def _extract_audio_urls(item: dict) -> list[str]:
    """Parse ACE-Step's ``result`` (a JSON string of ``{"file": ...}`` clips) into URLs.

    Relative ``/v1/audio?path=...`` files are qualified against the worker-local
    server; absolute URLs pass through unchanged.
    """
    result_raw = item.get("result", "[]")
    try:
        clips = json.loads(result_raw) if isinstance(result_raw, str) else result_raw or []
    except (ValueError, TypeError):
        clips = []
    urls: list[str] = []
    for clip in clips if isinstance(clips, list) else []:
        file = clip.get("file") if isinstance(clip, dict) else None
        if not file:
            continue
        urls.append(f"{API_BASE_URL}{file}" if file.startswith("/") else file)
    return urls


def _deliver_audio(urls: list[str], task_id: str) -> list[str]:
    """Make worker-local clips reachable by the platform.

    With ``ACEMUSIC_S3_BUCKET`` set, each clip is downloaded from the worker-local
    ACE-Step server and re-uploaded to S3, and a presigned GET URL is returned in its
    place. Without a bucket the worker-local URLs are returned unchanged (local /
    single-host use, where ``localhost`` is reachable). Raises :class:`HandlerError` if
    delivery is configured but fails, so the job surfaces a clean failure rather than
    handing the platform URLs it cannot fetch.
    """
    bucket = os.getenv("ACEMUSIC_S3_BUCKET")
    if not bucket:
        # Worker-local URLs only reach the platform when it shares the host (local / pod
        # use). On a RunPod serverless worker the platform is always remote, so missing
        # storage is a misconfiguration — fail loudly rather than return dead URLs the
        # client will silently discard.
        if os.getenv("RUNPOD_ENDPOINT_ID"):
            raise HandlerError("Serverless audio delivery requires ACEMUSIC_S3_BUCKET to be set")
        return urls
    if boto3 is None:
        raise HandlerError("ACEMUSIC_S3_BUCKET is set but boto3 is not installed")
    try:
        client, bucket, prefix, expiry = _s3_target()
        delivered: list[str] = []
        for index, url in enumerate(urls):
            ext = _audio_ext(url)
            key = "/".join(part for part in (prefix, "runpod", task_id, f"{index}{ext}") if part)
            # ponytail: the staging object under runpod/<task_id> is left for a bucket
            # lifecycle policy to expire; the platform stores its own canonical copy on
            # download, so in-handler deletion would need cross-component coordination.
            client.put_object(
                Bucket=bucket,
                Key=key,
                Body=_download_clip(url),
                ContentType=_content_type(ext),
            )
            delivered.append(
                client.generate_presigned_url("get_object", Params={"Bucket": bucket, "Key": key}, ExpiresIn=expiry)
            )
        return delivered
    except Exception as exc:  # noqa: BLE001 - any download/upload failure means undeliverable audio
        raise HandlerError(f"Failed to deliver audio to S3: {exc}") from exc


def _s3_target():
    """The staging bucket's client, bucket name, key prefix and link lifetime, from the ``ACEMUSIC_S3_*`` settings."""
    if boto3 is None:
        raise HandlerError("ACEMUSIC_S3_BUCKET is set but boto3 is not installed")
    client = boto3.client(
        "s3",
        region_name=os.getenv("ACEMUSIC_S3_REGION") or None,
        endpoint_url=os.getenv("ACEMUSIC_S3_ENDPOINT_URL") or None,
    )
    prefix = (os.getenv("ACEMUSIC_S3_PREFIX") or "").strip("/")
    return client, os.environ["ACEMUSIC_S3_BUCKET"], prefix, _s3_url_expiry()


def _download_clip(url: str) -> bytes:
    """Fetch raw clip bytes from the worker-local ACE-Step server.

    Mirrors :class:`acemusic.client.AceStepClient`: sends the ACE-Step bearer token when
    ``ACESTEP_API_KEY`` is set. The token is attached *only* for the worker-local server
    (``API_BASE_URL``) — ACE-Step may return absolute third-party URLs, and the
    credential must never be disclosed to an external result host.
    """
    headers = _local_headers() if _is_worker_local(url) else {}
    response = httpx.get(url, headers=headers, timeout=120.0, follow_redirects=True)
    response.raise_for_status()
    return response.content


def _is_worker_local(url: str) -> bool:
    """True only if ``url``'s parsed origin matches the worker-local ACE-Step server."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    return (parts.scheme, parts.hostname, parts.port) == (
        _LOCAL_ORIGIN.scheme,
        _LOCAL_ORIGIN.hostname,
        _LOCAL_ORIGIN.port,
    )


def _audio_ext(url: str) -> str:
    """Best-effort audio file extension from a clip URL (its ``path`` query, else path)."""
    parsed = urllib.parse.urlparse(url)
    candidate = urllib.parse.parse_qs(parsed.query).get("path", [""])[0] or parsed.path
    return os.path.splitext(candidate)[1] or ".wav"


def _content_type(ext: str) -> str:
    """MIME type for an audio extension, defaulting to a generic binary type."""
    if ext.lower() in (".mid", ".midi"):
        # The system's type table varies (some name it audio/sp-midi); MIDI files are audio/midi.
        return "audio/midi"
    return mimetypes.guess_type(f"clip{ext}")[0] or "application/octet-stream"


def _s3_url_expiry() -> int:
    """Presigned-URL lifetime in seconds (``ACEMUSIC_S3_URL_EXPIRY``, default 3600)."""
    raw = os.getenv("ACEMUSIC_S3_URL_EXPIRY", "3600")
    try:
        expiry = int(raw)
    except ValueError:
        logger.warning("Invalid ACEMUSIC_S3_URL_EXPIRY %r; defaulting to 3600s", raw)
        return 3600
    if expiry <= 0:
        logger.warning("Non-positive ACEMUSIC_S3_URL_EXPIRY %r; defaulting to 3600s", raw)
        return 3600
    return expiry


def _failure(message: str) -> dict:
    """Build the standard failed-output envelope."""
    return {"status": "failed", "error": message, "audio_urls": []}


def quiet_runpod_logs(env) -> None:
    """Keep RunPod's SDK at INFO unless the endpoint asks for more: at its default, DEBUG, it logs every handler
    output, a failure's full text included, on RunPod's log. Read once, when ``runpod`` is imported."""
    env.setdefault("RUNPOD_LOG_LEVEL", "INFO")


if __name__ == "__main__":  # pragma: no cover - exercised only inside the container
    quiet_runpod_logs(os.environ)
    import runpod

    runpod.serverless.start({"handler": handler})
