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
     volume, then exits.
  3. Poll the pod until that command finishes, then terminate the pod.
  4. Print the volume id to configure as ``ACEMUSIC_API_RUNPOD_NETWORK_VOLUME_ID``.

The volume PERSISTS after the temporary pod is gone (that is the whole point); the
script never deletes a volume. Re-running it detects the existing volume by name
and reuses it instead of creating a duplicate.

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
The default ``--download-cmd`` warms the Hugging Face cache on the volume by
starting the ACE-Step API server (which downloads weights into ``HF_HOME`` on
first load) and exiting once it reports healthy. Depending on how the published
image fetches weights you may need to override ``--download-cmd`` with the exact
download invocation for your image. The live download requires a paid GPU pod and
cannot be exercised in CI; ``--dry-run`` prints the full plan without spending.
"""

from __future__ import annotations

import argparse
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

# Approximate RunPod network-volume storage rate (USD per GB per month). Published
# pricing changes; this is a planning estimate shown before any spend, not a quote.
# Last verified: 2026-06-16.
STORAGE_RATE_USD_PER_GB_MONTH = 0.07

# v2 pod ``status`` values that mean the one-shot download command has finished
# (``ERROR`` = it finished badly). Other v2 statuses are PROVISIONING, STARTING, RUNNING.
_FAILED_POD_STATUSES = {"ERROR"}
_TERMINAL_POD_STATUSES = {"EXITED", "TERMINATED"} | _FAILED_POD_STATUSES

# The models the endpoint will load, in the order of ACE-Step's three model slots. The worker must be given the same
# ACESTEP_CONFIG_PATH* settings, and the API the same list as ACEMUSIC_API_RUNPOD_MODELS.
DEFAULT_MODELS = ("turbo",)
_CONFIG_PATH_VARS = ("ACESTEP_CONFIG_PATH", "ACESTEP_CONFIG_PATH2", "ACESTEP_CONFIG_PATH3")


def build_download_script(models: tuple[str, ...] | list[str] = DEFAULT_MODELS) -> str:
    """The default one-shot download, run in the temporary pod via ``bash -lc``.

    It starts the ACE-Step API, which downloads every model it is configured to load, waits until the server is
    healthy, then exits so the pod stops. ACE-Step keeps model files in ``<project>/checkpoints`` with no setting to
    move them, so that folder is first linked onto the volume (``models/checkpoints``, where the worker links it too);
    otherwise they would land on the pod's own disk and vanish with it.

    Crucially, this FAILS LOUDLY: if the server never becomes healthy (bad image, crash, OOM, or a failed weight
    download) the loop falls through with ``ready=0`` and the script exits non-zero *without* printing the success
    marker, so a pod that never populated the volume is not mistaken for a successful run. The probe uses Python
    rather than curl, which the worker image doesn't install.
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
    exports = "".join(f"export {var}={ace_step_model_name(m)}; " for var, m in zip(_CONFIG_PATH_VARS, models))
    probe = "python -c \"import urllib.request; urllib.request.urlopen('http://localhost:8001/v1/stats', timeout=5)\""
    return (
        "set -e; "
        "export HF_HOME=/workspace/models/.cache; "
        'mkdir -p "$HF_HOME" /workspace/models/checkpoints; '
        f"{exports}"
        "cd /app/ACE-Step-1.5; "
        "if [ ! -L checkpoints ]; then "
        "if [ -d checkpoints ]; then cp -an checkpoints/. /workspace/models/checkpoints/; rm -rf checkpoints; fi; "
        "ln -s /workspace/models/checkpoints checkpoints; fi; "
        "uv run acestep-api & SERVER_PID=$!; "
        "ready=0; "
        "for i in $(seq 1 180); do "
        f"if {probe} >/dev/null 2>&1; then ready=1; break; fi; "
        "sleep 10; "
        "done; "
        'kill "$SERVER_PID" 2>/dev/null || true; '
        'if [ "$ready" -ne 1 ]; then echo "ACE_STEP_WEIGHTS_FAILED: server never became healthy" >&2; exit 1; fi; '
        "echo ACE_STEP_WEIGHTS_READY"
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

    def _request(self, method: str, path: str, json_body: dict | None = None, params: dict | None = None) -> object:
        url = f"{self.base_url}{path}"
        try:
            response = httpx.request(
                method, url, headers=self._headers, json=json_body, params=params, timeout=self._timeout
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

    def create_network_volume(self, name: str, size_gb: int, data_center_id: str) -> dict:
        result = self._request(
            "POST", "/network-volumes", json_body={"name": name, "size": size_gb, "dataCenter": data_center_id}
        )
        return result if isinstance(result, dict) else {}

    def create_pod(self, payload: dict) -> dict:
        result = self._request("POST", "/pods", json_body=payload)
        return result if isinstance(result, dict) else {}

    def get_pod(self, pod_id: str) -> dict:
        result = self._request("GET", f"/pods/{pod_id}")
        return result if isinstance(result, dict) else {}

    def terminate_pod(self, pod_id: str) -> None:
        """Permanently delete the pod (204). Detaches, never deletes, a network volume.

        Valid from any pod status, so no separate stop is needed first (a v2
        ``stop`` action on an already-EXITED pod is rejected with 409).
        """
        self._request("DELETE", f"/pods/{pod_id}")


def estimate_storage_cost_usd_per_month(size_gb: int) -> float:
    """Approximate monthly storage cost for a network volume of ``size_gb``."""
    return size_gb * STORAGE_RATE_USD_PER_GB_MONTH


def find_volume_by_name(client: RunPodRestClient, name: str) -> dict | None:
    """Return the first existing volume with ``name``, or ``None`` (idempotency check)."""
    for volume in client.list_network_volumes():
        if volume.get("name") == name:
            return volume
    return None


def ensure_volume(client: RunPodRestClient, name: str, size_gb: int, data_center_id: str) -> tuple[dict, bool]:
    """Find-or-create the named volume. Returns ``(volume, created)``.

    Idempotent: an existing volume with the same name is reused (never duplicated),
    so re-running the setup script is safe.
    """
    existing = find_volume_by_name(client, name)
    if existing is not None:
        return existing, False
    created = client.create_network_volume(name=name, size_gb=size_gb, data_center_id=data_center_id)
    return created, True


def build_download_pod_payload(
    volume_id: str,
    image: str,
    gpu_type: str,
    download_cmd: list[str],
    name: str,
    data_center_id: str,
    container_disk_gb: int = CONTAINER_DISK_GB,
) -> dict:
    """Build the v2 ``POST /pods`` body for the temporary weight-download pod.

    The pod is pinned to ``data_center_id`` — a network volume lives in exactly one
    data center, and a pod can only attach a volume in the same one, so placing the
    pod elsewhere would fail to mount it. v2 requires an explicit mount ``path``
    (no default). ``cmd`` is the exec-form container CMD (v1 ``dockerStartCmd``);
    v2 rejects unknown fields with 422, so only documented fields are sent.
    """
    return {
        "name": name,
        "image": image,
        "gpu": {"id": gpu_type, "count": 1},
        "dataCenterIds": [data_center_id],
        "disk": container_disk_gb,
        "mounts": {"network": [{"volumeId": volume_id, "path": VOLUME_MOUNT_PATH}]},
        "cmd": download_cmd,
    }


def pod_status(pod: dict) -> str:
    """The pod's v2 ``status`` upper-cased (``""`` when absent)."""
    value = pod.get("status")
    return value.upper() if isinstance(value, str) else ""


def pod_is_finished(pod: dict) -> bool:
    """True once the pod's one-shot download command has exited (cleanly or not)."""
    return pod_status(pod) in _TERMINAL_POD_STATUSES


def wait_for_pod_finish(
    client: RunPodRestClient,
    pod_id: str,
    timeout: float,
    poll_interval: float,
    sleep=time.sleep,
    on_poll=None,
) -> str | None:
    """Poll the pod until its download command finishes or ``timeout`` elapses.

    Returns the terminal v2 status (e.g. ``"EXITED"``), or ``None`` on timeout. ``sleep``
    is injectable so tests can drive the loop without real delays; ``on_poll`` (if
    given) is called with the elapsed seconds after each non-terminal poll so a
    long download (20-40 min) shows progress instead of hanging silently.
    """
    start = time.monotonic()
    deadline = start + timeout
    while time.monotonic() < deadline:
        pod = client.get_pod(pod_id)
        if pod_is_finished(pod):
            return pod_status(pod)
        if on_poll is not None:
            on_poll(time.monotonic() - start)
        sleep(poll_interval)
    return None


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
) -> int:
    """Orchestrate the one-time setup. Returns a process exit code (0 = success)."""
    monthly = estimate_storage_cost_usd_per_month(size_gb)
    print("RunPod Network Volume setup (ACE-Step-1.5 weights)")
    print(f"  Volume name : {volume_name}")
    print(f"  Size        : {size_gb} GB")
    print(f"  Region      : {region}")
    print(f"  Worker image: {image}")
    print(f"  Download GPU: {gpu_type} (temporary pod, billed only while downloading)")
    print(
        f"  Estimated cost: ~${monthly:.2f}/month storage "
        f"(~${STORAGE_RATE_USD_PER_GB_MONTH:.2f}/GB/mo) + temporary GPU pod time during download."
    )

    if dry_run:
        print("\n[dry-run] No resources created. Planned actions:")
        print(f"  1. Find-or-create volume {volume_name!r} ({size_gb} GB) in {region}.")
        print(f"  2. Launch temporary {gpu_type} pod from {image} with the volume mounted at {VOLUME_MOUNT_PATH}.")
        print(f"  3. Run download command: {download_cmd}")
        print("  4. Wait for completion, then terminate the pod (volume persists).")
        return 0

    if not _confirm(assume_yes):
        print("Aborted; no resources created.")
        return 1

    volume, created = ensure_volume(client, name=volume_name, size_gb=size_gb, data_center_id=region)
    volume_id = volume.get("id")
    if not volume_id:
        print("ERROR: RunPod did not return a volume id.", file=sys.stderr)
        return 1
    print(f"{'Created' if created else 'Reusing existing'} volume: {volume_id}")

    pod_id = None
    try:
        payload = build_download_pod_payload(
            volume_id=volume_id,
            image=image,
            gpu_type=gpu_type,
            download_cmd=download_cmd,
            name=f"{volume_name}-weights-download",
            data_center_id=region,
            container_disk_gb=container_disk_gb,
        )
        pod = client.create_pod(payload)
        pod_id = pod.get("id")
        if not pod_id:
            print("ERROR: RunPod did not return a pod id.", file=sys.stderr)
            return 1
        print(f"Launched temporary download pod: {pod_id}. Waiting for weights to download...")
        finished = wait_for_pod_finish(
            client,
            pod_id,
            timeout=timeout,
            poll_interval=poll_interval,
            on_poll=lambda elapsed: print(f"  ...still downloading ({elapsed:.0f}s elapsed)"),
        )
        if finished is None:
            print(
                f"ERROR: download pod {pod_id} did not finish within {timeout:.0f}s. "
                "The pod is being terminated; re-run after checking RunPod logs.",
                file=sys.stderr,
            )
            return 1
        if finished in _FAILED_POD_STATUSES:
            print(
                f"ERROR: download pod {pod_id} ended in status {finished}. "
                "The pod is being terminated; check RunPod logs before re-running.",
                file=sys.stderr,
            )
            return 1
        print("Download pod finished.")
    finally:
        # Always clean up the temporary pod; the VOLUME is intentionally left intact.
        if pod_id:
            _cleanup_pod(client, pod_id)

    # Completion is detected from the pod reaching a terminal state; RunPod's REST
    # API does not reliably surface the container exit code, so confirm the pod log
    # shows the success marker before trusting the volume (the default command
    # prints ACE_STEP_WEIGHTS_READY on success and exits non-zero on failure).
    print("\nDone. Verify the pod log shows 'ACE_STEP_WEIGHTS_READY', then configure your API environment with:")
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
        "--container-disk",
        type=int,
        default=CONTAINER_DISK_GB,
        help="Container scratch disk (GB) for the temporary pod; raise for heavier custom images.",
    )
    parser.add_argument(
        "--download-cmd",
        default=None,
        help="Override the weight-download command (run via 'bash -lc'). Defaults to warming the HF cache.",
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
    parser.add_argument("--timeout", type=float, default=3600.0, help="Max seconds to wait for the download to finish.")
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
    )


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
