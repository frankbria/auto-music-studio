#!/usr/bin/env python3
"""One-time RunPod Network Volume setup for ACE-Step-1.5 model weights (US-11.5).

WHAT THIS DOES
==============
The platform's serverless workers (US-11.2/11.3) keep model weights *off* the
Docker image and load them at runtime from a shared RunPod Network Volume. This
script's pod mounts it at ``/workspace`` (``HF_HOME=/workspace/models/.cache``);
serverless endpoints always mount it at ``/runpod-volume``, where the handler reads
the same ``models/.cache`` tree (see ``docker/handler.py``, ``docker/Dockerfile`` and
``model-deployment.md`` §5.3). This script provisions that volume once and
populates it with weights so every future worker downloads nothing on cold start:

  1. Find-or-create the Network Volume (idempotent — safe to re-run).
  2. Spin up a *temporary* GPU pod from the US-11.3 image with the volume mounted,
     running a one-shot command that downloads the ACE-Step-1.5 weights into the
     volume, checks every expected weight file is there at a plausible size, and
     prints ``ACE_STEP_WEIGHTS_READY`` (or a line starting ``ACE_STEP_WEIGHTS_FAILED``).
  3. Read the pod's log until one of those two lines appears (or ``--timeout``
     passes), then terminate the pod. RunPod restarts a container that exits, so
     the pod never reaches EXITED on its own: the log line is the end signal.
  4. Print the volume id to configure as ``ACEMUSIC_API_RUNPOD_NETWORK_VOLUME_ID``.

The volume PERSISTS after the temporary pod is gone (that is the whole point); the
script never deletes a volume. Re-running it detects the existing volume by name
and data center and reuses it instead of creating a duplicate.

PREREQUISITES
=============
- A RunPod account and API key, exported as ``RUNPOD_API_KEY`` in the environment.
  (This is the Layer-1 / ops credential, read directly here — the API layer's
  ``ACEMUSIC_API_RUNPOD_*`` settings are separate.)
- The US-11.3 worker image published and pullable (default
  ``frankbria18/ace-step:latest``; override with ``--image``).

USAGE
=====
    export RUNPOD_API_KEY=...                      # required
    python scripts/runpod-setup.py --dry-run       # preview cost + plan, no changes
    python scripts/runpod-setup.py                 # provision (prompts to confirm)
    python scripts/runpod-setup.py --region US-OR-1 --size 150 --yes

After a successful run the script prints the volume id; set it in your API
environment:

    ACEMUSIC_API_RUNPOD_NETWORK_VOLUME_ID=<printed id>

and verify it via ``GET /api/v1/compute/remote/volume``.

NOTE ON THE WEIGHT-DOWNLOAD COMMAND
===================================
The default command runs ACE-Step's own downloader (``acestep-download``) into
``models/checkpoints`` on the volume. It skips models already there, so a restart
of the container (or a re-run of this script) downloads nothing twice. The
ACE-Step API server is NOT used: it loads models lazily, on the first request,
so a healthy server proves nothing about the weights. A ``--download-cmd``
override must print the same two marker lines, or the wait runs to ``--timeout``.
The live download requires a paid GPU pod and cannot be exercised in CI;
``--dry-run`` prints the full plan without spending.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import httpx

try:
    from acemusic.constants import VALID_MODELS, ace_step_model_name
except ModuleNotFoundError:  # run from a checkout without the package installed: use its src/
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    from acemusic.constants import VALID_MODELS, ace_step_model_name

# RunPod's management REST API v2. REST v1 (``https://rest.runpod.io/v1``) was
# retired on 2026-11-15 (https://docs.runpod.io/api-reference-v2/migrate-from-v1).
DEFAULT_REST_BASE_URL = "https://api.runpod.io/v2"
DEFAULT_IMAGE = "frankbria18/ace-step:latest"
DEFAULT_VOLUME_NAME = "ace-step-models"
DEFAULT_REGION = "EU-RO-1"
DEFAULT_SIZE_GB = 100
DEFAULT_GPU_TYPE = "NVIDIA GeForce RTX 4090"
# Where the image expects the weights volume (HF_HOME lives under here).
VOLUME_MOUNT_PATH = "/workspace"
# Container scratch disk for the temporary download pod (weights land on the
# volume, not here, so this only needs to fit the image + runtime).
CONTAINER_DISK_GB = 50

# RunPod network-volume storage rates (USD per GB per month) by tier, from GET /v2/catalog/datacenters
# (networkVolumePrice), the same in every data center that offers the tier. Pricing changes; this is a planning
# estimate shown before any spend, not a quote. Last verified: 2026-12-24. Some data centers offer only one tier
# (CA-MTL-1: HIGH_PERFORMANCE only), and without --volume-type RunPod uses the data center's default.
STORAGE_RATES_USD_PER_GB_MONTH = {"STANDARD": 0.09, "HIGH_PERFORMANCE": 0.14}

# v2 pod ``status`` values that mean the one-shot download command has finished
# (``ERROR`` = it finished badly). Other v2 statuses are PROVISIONING, STARTING, RUNNING.
_FAILED_POD_STATUSES = {"ERROR"}
_TERMINAL_POD_STATUSES = {"EXITED", "TERMINATED"} | _FAILED_POD_STATUSES

# The models the endpoint will load, in the order of ACE-Step's three model slots. The worker must be given the same
# ACESTEP_CONFIG_PATH* settings, and the API the same list as ACEMUSIC_API_RUNPOD_MODELS.
DEFAULT_MODELS = ("turbo",)
_CONFIG_PATH_VARS = ("ACESTEP_CONFIG_PATH", "ACESTEP_CONFIG_PATH2", "ACESTEP_CONFIG_PATH3")


# The download command's last line: exactly this on success, or a line starting with the failure marker. The wait
# reads the pod's log for them (see wait_for_download).
READY_MARKER = "ACE_STEP_WEIGHTS_READY"
FAILED_MARKER = "ACE_STEP_WEIGHTS_FAILED"

# Where the pod puts ACE-Step's checkpoints: on the volume, beside the HF cache, where the worker links them too.
VOLUME_CHECKPOINTS_DIR = f"{VOLUME_MOUNT_PATH}/models/checkpoints"

# The smallest size each weight file may have, about 95% of its size on Hugging Face (ACE-Step/Ace-Step1.5 and the
# sub-model repos, read 24 Dec 2026), so a missing or cut-off file fails the check. The main repo holds the VAE, the
# text encoder, the default 1.7B LM and the turbo DiT; every 2B DiT (turbo, base, sft) is 4,787,825,604 bytes.
_SHARED_WEIGHT_FLOORS = {
    "vae/diffusion_pytorch_model.safetensors": 320_000_000,  # 337,431,388
    "Qwen3-Embedding-0.6B/model.safetensors": 1_130_000_000,  # 1,191,586,416
    "acestep-5Hz-lm-1.7B/model.safetensors": 3_520_000_000,  # 3,708,521,528
}
_DIT_WEIGHT_FLOOR = 4_540_000_000
# The DiT that ACE-Step's main download already contains; any other model is a separate download.
_MAIN_DIT = "acestep-v15-turbo"


def expected_weight_files(models: tuple[str, ...] | list[str]) -> dict[str, int]:
    """Each weight file the volume must hold for ``models`` (relative to the checkpoints folder), with its floor."""
    files = dict(_SHARED_WEIGHT_FLOORS)
    for model in models:
        files[f"{ace_step_model_name(model)}/model.safetensors"] = _DIT_WEIGHT_FLOOR
    return files


def build_weights_check(models: tuple[str, ...] | list[str], checkpoints_dir: str = VOLUME_CHECKPOINTS_DIR) -> str:
    """Python source (one line, for ``python -c``) that checks the weight files and exits 1 if any is short.

    It prints each file's size, then on a shortfall one ``ACE_STEP_WEIGHTS_FAILED`` line naming every missing or
    too-small file. It uses single quotes only, so it can sit inside double quotes in the shell command.
    """
    need = expected_weight_files(models)
    return (
        "import os, sys; "
        f"d = {checkpoints_dir!r}; "
        f"need = {need!r}; "
        "sizes = {p: (os.path.getsize(os.path.join(d, p)) if os.path.isfile(os.path.join(d, p)) else -1) "
        "for p in need}; "
        "[print('weights check: %s %d bytes' % (p, s)) for p, s in sizes.items()]; "
        "bad = ['%s (%d bytes, want at least %d)' % (p, s, need[p]) for p, s in sizes.items() if s < need[p]]; "
        f"print('{FAILED_MARKER}: missing or too small: ' + '; '.join(bad)) if bad else None; "
        "sys.exit(1 if bad else 0)"
    )


def build_download_script(models: tuple[str, ...] | list[str] = DEFAULT_MODELS) -> str:
    """The default one-shot download, run in the temporary pod via ``bash -lc``.

    It runs ACE-Step's own downloader (``acestep-download``): the main model (VAE, text encoder, LM and the turbo
    DiT), then each other DiT asked for. The downloader skips what is already on the volume, so when RunPod restarts
    the container after it exits, the second run downloads nothing. ACE-Step keeps model files in
    ``<project>/checkpoints`` with no setting to move them, so that folder is first linked onto the volume
    (``models/checkpoints``, where the worker links it too); otherwise they would land on the pod's own disk.

    It FAILS LOUDLY: a failed download, or any weight file missing or smaller than its floor, prints a line starting
    ``ACE_STEP_WEIGHTS_FAILED`` and exits 1. ``ACE_STEP_WEIGHTS_READY`` is printed only after the size check passes.
    The ACE-Step API server is not started: it loads models on the first request, so its health says nothing about
    the weights (the cause of the false READY on 24 Dec 2026).
    """
    if not 1 <= len(models) <= len(_CONFIG_PATH_VARS):
        raise ValueError("Give one to three models: an ACE-Step server loads at most three.")
    unknown = sorted(set(models) - VALID_MODELS)
    if unknown:
        raise ValueError(f"Unknown model(s) {unknown}; choose from {sorted(VALID_MODELS)}.")
    xl = sorted(m for m in models if m.startswith("xl-"))
    if xl:
        # Refused here, before a paid pod starts: ACE-Step's download map (MODEL_REPO_MAPPING) has no XL entries, so
        # the server could never fetch them and the run would only fail after its whole wait.
        raise ValueError(
            f"{xl} can't be downloaded this way yet: ACE-Step's download map has no XL entries. "
            "Use --download-cmd with a download that fetches them."
        )
    dirs = [ace_step_model_name(m) for m in models]
    exports = "".join(f"export {var}={name}; " for var, name in zip(_CONFIG_PATH_VARS, dirs))
    ckpt = VOLUME_CHECKPOINTS_DIR
    extra = "".join(
        f"if ! uv run acestep-download --model {name} --skip-main --dir {ckpt}; then "
        f'echo "{FAILED_MARKER}: download of {name} failed"; exit 1; fi; '
        for name in dirs
        if name != _MAIN_DIT
    )
    return (
        "set -e; "
        "export HF_HOME=/workspace/models/.cache; "
        f'mkdir -p "$HF_HOME" {ckpt}; '
        f"{exports}"
        "cd /app/ACE-Step-1.5; "
        "if [ ! -L checkpoints ]; then "
        f"if [ -d checkpoints ]; then cp -an checkpoints/. {ckpt}/; rm -rf checkpoints; fi; "
        f"ln -s {ckpt} checkpoints; fi; "
        f"if ! uv run acestep-download --dir {ckpt}; then "
        f'echo "{FAILED_MARKER}: download of the main model failed"; exit 1; fi; '
        f"{extra}"
        f'python -c "{build_weights_check(models, ckpt)}"; '
        f"echo {READY_MARKER}"
    )


DEFAULT_DOWNLOAD_CMD = ["bash", "-lc", build_download_script()]


# Guard against a misbehaving paginator; at v2's default 1,000 items per page this
# is far beyond any real account's volume count.
_MAX_LIST_PAGES = 100


class RunPodRestError(RuntimeError):
    """A RunPod management REST API call failed (transport error or non-2xx)."""


def _problem_detail(response: httpx.Response) -> str:
    """Best-effort text of a v2 RFC 9457 ``application/problem+json`` error body."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:200]
    if not isinstance(body, dict):
        return str(body)[:200]
    parts = [str(body[k]) for k in ("title", "detail") if body.get(k)]
    errors = body.get("errors")
    if isinstance(errors, list):
        parts.extend(str(e) for e in errors)
    return "; ".join(parts) or str(body)[:200]


def _log_event_line(data: str) -> str:
    """The log line of one SSE ``data:`` payload (``{"ts", "source", "line"}``); the raw text if it isn't JSON."""
    try:
        event = json.loads(data)
    except ValueError:
        return data
    if isinstance(event, dict) and isinstance(event.get("line"), str):
        return event["line"]
    return data


class RunPodRestClient:
    """Thin synchronous wrapper over RunPod's management REST API (v2).

    Uses ``httpx`` (the platform's HTTP client) with Bearer auth, mirroring
    ``acemusic.runpod_client.RunPodClient`` rather than pulling in the RunPod SDK.
    v2 differs from the retired v1 in more than the base URL: resource paths
    (``/network-volumes``), request field names (``dataCenter``, ``image``,
    ``gpu``, ``disk``, ``mounts``, ``cmd``), list envelopes with cursor pagination,
    and ``status`` in place of ``desiredStatus``.
    """

    def __init__(self, api_key: str, base_url: str = DEFAULT_REST_BASE_URL, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self._headers = {"Authorization": f"Bearer {api_key}"}
        self._timeout = timeout

    def _request(
        self,
        method: str,
        path: str,
        json_body: dict | None = None,
        params: dict | None = None,
        timeout: float | None = None,
    ) -> object:
        url = f"{self.base_url}{path}"
        try:
            response = httpx.request(
                method, url, headers=self._headers, json=json_body, params=params, timeout=timeout or self._timeout
            )
        except httpx.HTTPError as exc:
            raise RunPodRestError(f"RunPod API {method} {path} failed: {exc}") from exc
        if response.is_error:
            raise RunPodRestError(
                f"RunPod API {method} {path} failed: HTTP {response.status_code}: {_problem_detail(response)}"
            )
        if not response.content:
            return {}
        try:
            return response.json()
        except ValueError as exc:
            raise RunPodRestError(f"RunPod API {method} {path} returned non-JSON body") from exc

    def list_network_volumes(self) -> list[dict]:
        """All network volumes, following v2 cursor pagination to the last page."""
        volumes: list[dict] = []
        params: dict = {}
        seen_cursors: set[str] = set()
        for _ in range(_MAX_LIST_PAGES):
            payload = self._request("GET", "/network-volumes", params=params or None)
            if not isinstance(payload, dict):
                raise RunPodRestError("RunPod API GET /network-volumes returned an unexpected body")
            page = payload.get("networkVolumes")
            if isinstance(page, list):
                volumes.extend(v for v in page if isinstance(v, dict))
            pagination = payload.get("pagination") or {}
            cursor = pagination.get("nextCursor") if isinstance(pagination, dict) else None
            if not (isinstance(pagination, dict) and pagination.get("hasNextPage") and cursor):
                return volumes
            if cursor in seen_cursors:
                raise RunPodRestError("RunPod API GET /network-volumes repeated a pagination cursor")
            seen_cursors.add(cursor)
            params = {"cursor": cursor}
        raise RunPodRestError(f"RunPod API GET /network-volumes exceeded {_MAX_LIST_PAGES} pages")

    def create_network_volume(
        self, name: str, size_gb: int, data_center_id: str, volume_type: str | None = None
    ) -> dict:
        """Create a volume. ``volume_type`` (``STANDARD`` or ``HIGH_PERFORMANCE``) is sent only when given; without
        it RunPod uses the data center's default tier. The tier can't be changed after creation."""
        body: dict = {"name": name, "size": size_gb, "dataCenter": data_center_id}
        if volume_type:
            body["type"] = volume_type
        result = self._request("POST", "/network-volumes", json_body=body)
        return result if isinstance(result, dict) else {}

    def list_pod_catalog(self, kind: str) -> list[dict]:
        """``GET /catalog/gpus`` or ``/catalog/cpus`` with each type's stock per data center, for pods."""
        payload = self._request("GET", f"/catalog/{kind}", params={"include": "AVAILABILITY", "product": "POD"})
        items = payload.get(kind) if isinstance(payload, dict) else None
        return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []

    def create_pod(self, payload: dict) -> dict:
        result = self._request("POST", "/pods", json_body=payload)
        return result if isinstance(result, dict) else {}

    def get_pod(self, pod_id: str, timeout: float | None = None) -> dict:
        """The pod; ``timeout`` (seconds) bounds the request, so a caller with a deadline is never held past it."""
        result = self._request("GET", f"/pods/{pod_id}", timeout=min(timeout, self._timeout) if timeout else None)
        return result if isinstance(result, dict) else {}

    def pod_log_lines(
        self,
        pod_id: str,
        last_event_id: str | None = None,
        read_timeout: float = 30.0,
        request_timeout: float | None = None,
    ):
        """Yield ``(event_id, line)`` for each container log line of the pod (``GET /pods/{id}/logs``, SSE).

        The stream replays the log from the start, or from just after ``last_event_id`` when given (RunPod's
        resumable reconnect). It ends when RunPod closes it or when no line arrives within ``read_timeout`` seconds;
        the caller reconnects. ``request_timeout`` bounds connecting, as ``read_timeout`` bounds each read. A non-2xx
        answer or a transport error raises ``RunPodRestError``.
        """
        headers = dict(self._headers, Accept="text/event-stream")
        if last_event_id:
            headers["Last-Event-ID"] = last_event_id
        path = f"/pods/{pod_id}/logs"
        connect = min(request_timeout, self._timeout) if request_timeout else self._timeout
        timeout = httpx.Timeout(connect, read=read_timeout)
        event_id = None
        try:
            with httpx.stream(
                "GET", f"{self.base_url}{path}", headers=headers, params={"source": "container"}, timeout=timeout
            ) as response:
                if response.is_error:
                    response.read()
                    raise RunPodRestError(
                        f"RunPod API GET {path} failed: HTTP {response.status_code}: {_problem_detail(response)}"
                    )
                for raw in response.iter_lines():
                    if raw.startswith("id:"):
                        event_id = raw[3:].strip()
                    elif raw.startswith("data:"):
                        yield event_id, _log_event_line(raw[5:].strip())
        except httpx.ReadTimeout:
            return  # quiet for read_timeout seconds: the caller checks the pod and reconnects
        except httpx.HTTPError as exc:
            raise RunPodRestError(f"RunPod API GET {path} failed: {exc}") from exc

    def terminate_pod(self, pod_id: str) -> None:
        """Permanently delete the pod (204). Detaches, never deletes, a network volume.

        Valid from any pod status, so no separate stop is needed first (a v2
        ``stop`` action on an already-EXITED pod is rejected with 409).
        """
        self._request("DELETE", f"/pods/{pod_id}")


def estimate_storage_cost_usd_per_month(size_gb: int, volume_type: str | None = None) -> float:
    """Approximate monthly storage cost for a network volume of ``size_gb`` in tier ``volume_type``.

    With no tier given, the higher (high-performance) rate, since the data center's default may be that tier.
    """
    return size_gb * STORAGE_RATES_USD_PER_GB_MONTH[volume_type or "HIGH_PERFORMANCE"]


def find_volume_by_name(client: RunPodRestClient, name: str, data_center_id: str | None = None) -> dict | None:
    """Return the first existing volume with ``name`` (in ``data_center_id`` when given), or ``None``."""
    for volume in client.list_network_volumes():
        if volume.get("name") != name:
            continue
        if data_center_id is None or volume.get("dataCenter") == data_center_id:
            return volume
    return None


def ensure_volume(
    client: RunPodRestClient, name: str, size_gb: int, data_center_id: str, volume_type: str | None = None
) -> tuple[dict, bool]:
    """Find-or-create the named volume in ``data_center_id``. Returns ``(volume, created)``.

    Idempotent: an existing volume with the same name in the same data center is reused (never duplicated), so
    re-running the setup script is safe. One in another data center is not reused: a pod can only mount a volume in
    its own data center. A reused volume whose tier differs from ``volume_type`` is refused rather than silently
    used, since the tier can't be changed.
    """
    existing = find_volume_by_name(client, name, data_center_id)
    if existing is not None:
        if volume_type and existing.get("type") and existing["type"] != volume_type:
            raise RunPodRestError(
                f"Volume {name!r} ({existing.get('id')}) in {data_center_id} is {existing['type']}, not {volume_type}; "
                "a volume's tier can't be changed. Delete it or pass a different --volume-name."
            )
        return existing, False
    created = client.create_network_volume(
        name=name, size_gb=size_gb, data_center_id=data_center_id, volume_type=volume_type
    )
    return created, True


def build_download_pod_payload(
    volume_id: str,
    image: str,
    gpu_type: str | None,
    download_cmd: list[str],
    name: str,
    data_center_id: str,
    container_disk_gb: int = CONTAINER_DISK_GB,
    compute: dict | None = None,
) -> dict:
    """Build the v2 ``POST /pods`` body for the temporary weight-download pod.

    The pod is pinned to ``data_center_id`` — a network volume lives in exactly one
    data center, and a pod can only attach a volume in the same one, so placing the
    pod elsewhere would fail to mount it. v2 requires an explicit mount ``path``
    (no default). ``cmd`` is the exec-form container CMD (v1 ``dockerStartCmd``);
    v2 rejects unknown fields with 422, so only documented fields are sent. ``compute`` (from
    :func:`download_pod_options`) replaces ``gpu_type``: ``{"gpu": {...}}`` or ``{"cpu": {...}}``.
    """
    return {
        "name": name,
        "image": image,
        **(compute or {"gpu": {"id": gpu_type, "count": 1}}),
        "dataCenterIds": [data_center_id],
        "disk": container_disk_gb,
        "mounts": {"network": [{"volumeId": volume_id, "path": VOLUME_MOUNT_PATH}]},
        "cmd": download_cmd,
    }


#: Catalog stock levels that mean a type can be had in a data center now.
_IN_STOCK = {"LOW", "MEDIUM", "HIGH"}


def _in_stock_at(item: dict, data_center_id: str) -> bool:
    centers = item.get("dataCenters")
    return isinstance(centers, list) and any(
        isinstance(c, dict) and c.get("id") == data_center_id and str(c.get("availability", "")).upper() in _IN_STOCK
        for c in centers
    )


def _cpu_count_for(item: dict, container_disk_gb: int) -> int | None:
    """The fewest vCPUs (a power of two, as v2 requires) that this flavor allows with ``container_disk_gb`` of disk."""
    vcpu = item.get("vcpu") if isinstance(item.get("vcpu"), dict) else {}
    low, high = int(vcpu.get("min") or 2), int(vcpu.get("max") or 0)
    disk_per_vcpu = float(item.get("maxContainerDiskGbPerVcpu") or 0)
    count = 2
    while count <= high:
        if count >= low and count * disk_per_vcpu >= container_disk_gb:
            return count
        count *= 2
    return None


def download_pod_options(gpus: list[dict], cpus: list[dict], data_center_id: str, container_disk_gb: int) -> list[dict]:
    """Every pod type in stock at ``data_center_id``, CPU or GPU, cheapest first (secure-cloud list price).

    Each option is ``{"label", "compute", "usd_per_hour"}``; ``compute`` goes into the pod body. Downloading the
    weights needs no GPU, so a CPU pod serves when one is cheaper or the only kind free.
    """
    options = []
    for gpu in gpus:
        price = (gpu.get("price") or {}).get("secure") if isinstance(gpu.get("price"), dict) else None
        if gpu.get("id") and isinstance(price, (int, float)) and price > 0 and _in_stock_at(gpu, data_center_id):
            options.append(
                {"label": f"GPU {gpu['id']}", "compute": {"gpu": {"id": gpu["id"], "count": 1}}, "usd_per_hour": price}
            )
    for cpu in cpus:
        per_vcpu = (cpu.get("price") or {}).get("securePerVcpu") if isinstance(cpu.get("price"), dict) else None
        count = _cpu_count_for(cpu, container_disk_gb)
        if (
            cpu.get("id")
            and isinstance(per_vcpu, (int, float))
            and per_vcpu > 0
            and count
            and _in_stock_at(cpu, data_center_id)
        ):
            options.append(
                {
                    "label": f"CPU {cpu['id']} x{count}",
                    "compute": {"cpu": {"id": cpu["id"], "vcpuCount": count}},
                    "usd_per_hour": per_vcpu * count,
                }
            )
    return sorted(options, key=lambda o: o["usd_per_hour"])


def _out_of_stock(exc: RunPodRestError) -> bool:
    """Whether RunPod refused a pod only because that type had just gone (its HTTP 400 for no free instances)."""
    text = str(exc).lower()
    return "http 400" in text and "instances available" in text


def pod_status(pod: dict) -> str:
    """The pod's v2 ``status`` upper-cased (``""`` when absent)."""
    value = pod.get("status")
    return value.upper() if isinstance(value, str) else ""


def pod_is_finished(pod: dict) -> bool:
    """True once the pod's one-shot download command has exited (cleanly or not)."""
    return pod_status(pod) in _TERMINAL_POD_STATUSES


def classify_log_line(line: str) -> str | None:
    """``"ready"`` for the success marker line, ``"failed"`` for a failure-marker line, else ``None``.

    The success line must be the marker alone, so a line that merely mentions it (a shell trace, say) can't end the
    wait as a success.
    """
    text = line.strip()
    if text == READY_MARKER:
        return "ready"
    if text.startswith(FAILED_MARKER):
        return "failed"
    return None


# Longest wait for one log line before checking the pod's status and reconnecting.
_LOG_READ_TIMEOUT = 30.0


def wait_for_download(
    client: RunPodRestClient,
    pod_id: str,
    timeout: float,
    poll_interval: float,
    sleep=time.sleep,
    on_poll=None,
    clock=time.monotonic,
) -> tuple[str, str]:
    """Read the pod's log until the download command reports, the pod ends, or ``timeout`` passes.

    Returns ``(outcome, detail)``:
      - ``("ready", line)``: the ``ACE_STEP_WEIGHTS_READY`` line appeared;
      - ``("failed", line)``: an ``ACE_STEP_WEIGHTS_FAILED`` line appeared, or the pod went to ERROR;
      - ``("ended", status)``: the pod stopped (EXITED/TERMINATED) without either line;
      - ``("timeout", "")``: neither within ``timeout`` seconds.

    The pod's status alone can't say the command finished: RunPod restarts a container that exits, so the pod stays
    RUNNING (24 Dec 2026: an hour of a pod re-running a finished command). The log is read again after each status
    check, resuming after the last line seen. ``sleep`` and ``clock`` are injectable for tests; ``on_poll`` gets the
    elapsed seconds after each status check, so a long download shows progress.

    ``timeout`` is a hard limit, because the cost cap (``--max-cost-usd``) is priced on it: every log read, status
    check and sleep gets at most the time left, and a status check cut off at the deadline is a timeout. The caller
    terminates the pod as soon as this returns.
    """
    start = clock()
    deadline = start + timeout
    last_event_id = None
    log_error_shown = False

    def scan_log() -> tuple[str, str] | None:
        nonlocal last_event_id, log_error_shown
        left = deadline - clock()
        if left <= 0:
            return None
        try:
            for event_id, line in client.pod_log_lines(
                pod_id, last_event_id, read_timeout=min(_LOG_READ_TIMEOUT, left), request_timeout=left
            ):
                if event_id:
                    last_event_id = event_id
                outcome = classify_log_line(line)
                if outcome is not None:
                    return outcome, line.strip()
                if clock() >= deadline:
                    return None
        except RunPodRestError as exc:
            if not log_error_shown:  # e.g. before the container exists; the status checks go on regardless
                print(f"  (pod log not readable yet: {exc})")
                log_error_shown = True
        return None

    while clock() < deadline:
        found = scan_log()
        if found is not None:
            return found
        left = deadline - clock()
        if left <= 0:
            break
        try:
            status = pod_status(client.get_pod(pod_id, timeout=left))
        except RunPodRestError:
            if clock() >= deadline:  # cut off by the deadline, not refused
                break
            raise
        if status in _FAILED_POD_STATUSES:
            return "failed", f"pod status {status}"
        if status in _TERMINAL_POD_STATUSES:
            # A last read, for a line written between the end of the stream and the status check.
            return scan_log() or ("ended", status)
        if on_poll is not None:
            on_poll(clock() - start)
        sleep(max(0.0, min(poll_interval, deadline - clock())))
    return "timeout", ""


def _confirm(assume_yes: bool, prompt: str = "Proceed and create RunPod resources? [y/N] ") -> bool:
    if assume_yes:
        return True
    answer = input(prompt).strip().lower()
    return answer in ("y", "yes")


def run_setup(
    client: RunPodRestClient,
    *,
    volume_name: str,
    size_gb: int,
    region: str,
    image: str,
    gpu_type: str,
    download_cmd: list[str],
    timeout: float,
    poll_interval: float,
    dry_run: bool,
    assume_yes: bool,
    container_disk_gb: int = CONTAINER_DISK_GB,
    volume_type: str | None = None,
    any_pod: bool = False,
    max_cost_usd: float | None = None,
) -> int:
    """Orchestrate the one-time setup. Returns a process exit code (0 = success).

    With ``any_pod``, the download pod is the cheapest CPU or GPU type in stock in ``region`` whose price for the
    whole ``timeout`` stays within ``max_cost_usd``; when RunPod has just run out of one, the next is tried.
    """
    if any_pod and not (max_cost_usd and max_cost_usd > 0):
        print("ERROR: --any-pod needs --max-cost-usd, so the pod's price is capped.", file=sys.stderr)
        return 2
    monthly = estimate_storage_cost_usd_per_month(size_gb, volume_type)
    rate = monthly / size_gb if size_gb else 0.0
    print("RunPod Network Volume setup (ACE-Step-1.5 weights)")
    print(f"  Volume name : {volume_name}")
    print(f"  Size        : {size_gb} GB")
    print(f"  Volume type : {volume_type or 'the data center default'}")
    print(f"  Region      : {region}")
    print(f"  Worker image: {image}")
    if any_pod:
        print(
            f"  Download pod: the cheapest CPU or GPU type free in {region}, at most "
            f"${max_cost_usd * 3600 / timeout:.2f}/hour so {timeout:.0f}s costs at most ${max_cost_usd:.2f} "
            "(temporary pod, billed only while downloading)"
        )
    else:
        print(f"  Download GPU: {gpu_type} (temporary pod, billed only while downloading)")
    print(
        f"  Estimated cost: ~${monthly:.2f}/month storage "
        f"(~${rate:.2f}/GB/mo{'' if volume_type else ', if the default tier is high-performance'}) "
        "+ temporary pod time during download."
    )

    if dry_run:
        print("\n[dry-run] No resources created. Planned actions:")
        print(f"  1. Find-or-create volume {volume_name!r} ({size_gb} GB) in {region}.")
        if any_pod:
            what = (
                f"a temporary pod of the cheapest type free in {region} (read from RunPod's catalog at run time), "
                f"within ${max_cost_usd * 3600 / timeout:.2f}/hour,"
            )
        else:
            what = f"a temporary {gpu_type} pod"
        print(f"  2. Launch {what} from {image} with the volume mounted at {VOLUME_MOUNT_PATH}.")
        print(f"  3. Run download command: {download_cmd}")
        print(
            f"  4. Read the pod log for {READY_MARKER} or {FAILED_MARKER} (at most {timeout:.0f}s), "
            "then terminate the pod (volume persists)."
        )
        return 0

    if not _confirm(assume_yes):
        print("Aborted; no resources created.")
        return 1

    volume, created = ensure_volume(
        client, name=volume_name, size_gb=size_gb, data_center_id=region, volume_type=volume_type
    )
    volume_id = volume.get("id")
    if not volume_id:
        print("ERROR: RunPod did not return a volume id.", file=sys.stderr)
        return 1
    print(f"{'Created' if created else 'Reusing existing'} volume: {volume_id}")

    if any_pod:
        ceiling = max_cost_usd * 3600 / timeout
        options = download_pod_options(
            client.list_pod_catalog("gpus"), client.list_pod_catalog("cpus"), region, container_disk_gb
        )
        affordable = [o for o in options if o["usd_per_hour"] <= ceiling]
        print(f"Pod types free in {region}: {len(options)}; within ${ceiling:.2f}/hour: {len(affordable)}.")
        if not affordable:
            print(f"ERROR: no pod type is free in {region} within ${ceiling:.2f}/hour.", file=sys.stderr)
            return 1
        computes = [(o["label"], o["compute"]) for o in affordable]
    else:
        computes = [(f"GPU {gpu_type}", None)]

    pod_id = None
    try:
        pod = {}
        for index, (label, compute) in enumerate(computes):
            payload = build_download_pod_payload(
                volume_id=volume_id,
                image=image,
                gpu_type=gpu_type,
                download_cmd=download_cmd,
                name=f"{volume_name}-weights-download",
                data_center_id=region,
                container_disk_gb=container_disk_gb,
                compute=compute,
            )
            try:
                pod = client.create_pod(payload)
            except RunPodRestError as exc:
                if any_pod and _out_of_stock(exc) and index + 1 < len(computes):
                    print(f"  {label}: none free now; trying the next type.")
                    continue
                raise
            print(f"  Download pod type: {label}")
            break
        pod_id = pod.get("id")
        if not pod_id:
            print("ERROR: RunPod did not return a pod id.", file=sys.stderr)
            return 1
        print(f"Launched temporary download pod: {pod_id}. Waiting for weights to download...")
        outcome, detail = wait_for_download(
            client,
            pod_id,
            timeout=timeout,
            poll_interval=poll_interval,
            on_poll=lambda elapsed: print(f"  ...still downloading ({elapsed:.0f}s elapsed)"),
        )
        if outcome == "timeout":
            print(
                f"ERROR: download pod {pod_id} printed neither {READY_MARKER} nor {FAILED_MARKER} within "
                f"{timeout:.0f}s. The pod is being terminated; check its RunPod log before re-running.",
                file=sys.stderr,
            )
            return 1
        if outcome == "failed":
            print(
                f"ERROR: the download failed ({detail}). The pod is being terminated; "
                "check its RunPod log before re-running.",
                file=sys.stderr,
            )
            return 1
        if outcome != "ready":
            print(
                f"ERROR: download pod {pod_id} stopped ({detail}) without printing {READY_MARKER}. "
                "The pod is being terminated; check its RunPod log before re-running.",
                file=sys.stderr,
            )
            return 1
        print(f"Weights checked on the volume: the pod printed {READY_MARKER}.")
    finally:
        # Always clean up the temporary pod, as soon as the wait ends; the VOLUME is intentionally left intact.
        if pod_id:
            _cleanup_pod(client, pod_id)

    print("\nDone. Configure your API environment with:")
    print(f"  ACEMUSIC_API_RUNPOD_NETWORK_VOLUME_ID={volume_id}")
    return 0


def _cleanup_pod(client: RunPodRestClient, pod_id: str) -> None:
    """Terminate the temporary pod, warning (not raising) if that fails."""
    try:
        client.terminate_pod(pod_id)
    except RunPodRestError as exc:
        print(f"WARNING: failed to terminate pod {pod_id}: {exc}. Delete it in the RunPod console.", file=sys.stderr)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Provision the RunPod Network Volume with ACE-Step-1.5 weights (idempotent).",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--region", default=DEFAULT_REGION, help="RunPod data center id for the volume.")
    parser.add_argument("--size", type=int, default=DEFAULT_SIZE_GB, help="Volume size in GB.")
    parser.add_argument("--volume-name", default=DEFAULT_VOLUME_NAME, help="Volume name (used for idempotency).")
    parser.add_argument(
        "--image",
        default=DEFAULT_IMAGE,
        help="Worker image to run in the temporary pod. Pin to a digest/tag (not ':latest') for reproducible runs.",
    )
    parser.add_argument("--gpu-type", default=DEFAULT_GPU_TYPE, help="GPU type id for the temporary download pod.")
    parser.add_argument(
        "--any-pod",
        action="store_true",
        help="Use the cheapest CPU or GPU pod type free in --region instead of --gpu-type (needs --max-cost-usd).",
    )
    parser.add_argument(
        "--max-cost-usd",
        type=float,
        default=None,
        help="With --any-pod: only pod types whose price for the whole --timeout is at most this many USD.",
    )
    parser.add_argument(
        "--container-disk",
        type=int,
        default=CONTAINER_DISK_GB,
        help="Container scratch disk (GB) for the temporary pod; raise for heavier custom images.",
    )
    parser.add_argument(
        "--download-cmd",
        default=None,
        help=(
            f"Override the weight-download command (run via 'bash -lc'). It must print {READY_MARKER} alone on a line "
            f"when the weights are in, or a line starting {FAILED_MARKER}; the wait ends only on those (or --timeout)."
        ),
    )
    parser.add_argument(
        "--volume-type",
        choices=("STANDARD", "HIGH_PERFORMANCE"),
        default=None,
        help="Storage tier for a new volume (immutable). Default: the data center's default tier.",
    )
    parser.add_argument(
        "--models",
        default=",".join(DEFAULT_MODELS),
        help=(
            "Comma-separated models to download, one to three, the first being the primary (e.g. turbo,base). Give "
            "the endpoint the matching ACESTEP_CONFIG_PATH* settings and the API ACEMUSIC_API_RUNPOD_MODELS. XL "
            "models aren't downloadable this way yet: ACE-Step's download map has no XL entries. Ignored with "
            "--download-cmd."
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=1800.0,
        help="Max seconds to wait for the download (the pod is terminated then, so this caps its billing).",
    )
    parser.add_argument("--poll-interval", type=float, default=15.0, help="Seconds between pod-status polls.")
    parser.add_argument("--dry-run", action="store_true", help="Print the plan and cost estimate; make no changes.")
    parser.add_argument("--yes", action="store_true", help="Skip the confirmation prompt.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    api_key = os.environ.get("RUNPOD_API_KEY")
    if not api_key and not args.dry_run:
        print("ERROR: RUNPOD_API_KEY is not set in the environment.", file=sys.stderr)
        return 2

    if args.download_cmd:
        download_cmd = ["bash", "-lc", args.download_cmd]
    else:
        try:
            models = [m.strip() for m in args.models.split(",") if m.strip()]
            download_cmd = ["bash", "-lc", build_download_script(models)]
        except ValueError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
    client = RunPodRestClient(api_key=api_key or "")
    try:
        return _run_setup_from_args(client, args, download_cmd)
    except RunPodRestError as exc:
        # Any pod already created was terminated by run_setup's cleanup; volumes persist.
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def _run_setup_from_args(client: RunPodRestClient, args: argparse.Namespace, download_cmd: list[str]) -> int:
    return run_setup(
        client,
        volume_name=args.volume_name,
        size_gb=args.size,
        region=args.region,
        image=args.image,
        gpu_type=args.gpu_type,
        download_cmd=download_cmd,
        timeout=args.timeout,
        poll_interval=args.poll_interval,
        dry_run=args.dry_run,
        assume_yes=args.yes,
        container_disk_gb=args.container_disk,
        volume_type=args.volume_type,
        any_pod=args.any_pod,
        max_cost_usd=args.max_cost_usd,
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
