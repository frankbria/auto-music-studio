"""Remote RunPod Network Volume info (US-11.5).

Backs ``GET /api/v1/compute/remote/volume``: looks up the configured persisted
weights volume via RunPod's *management* REST API v2 (``api.runpod.io/v2``) — a
different host from the serverless API the routing/status code talks to. The
volume is provisioned once by ``scripts/runpod-setup.py`` and mounted by every
serverless worker, so this endpoint lets an operator confirm it exists and
inspect its size/region before relying on remote generation.

Kept transport-agnostic like the sibling ``compute_status`` module: it returns a
model on success and raises typed domain errors otherwise, so the router stays
thin and owns the HTTP-status mapping (503 unconfigured / 404 missing / 502
upstream failure).

RunPod's ``GET /v2/network-volumes/{id}`` returns the volume object directly —
``{"id", "name", "size", "dataCenter", "type"}`` (``size`` in GB) — or 404 when the
id is unknown. (REST v1's ``GET /v1/networkvolumes`` list, with ``dataCenterId``,
was retired on 2026-11-15.) The API does not expose live usage, so ``used_gb`` is
always ``None`` for now.
"""

import logging
from urllib.parse import quote

import httpx
from pydantic import BaseModel

from ..settings import ApiSettings

NETWORK_VOLUMES_PATH = "/network-volumes"
# Host of the retired REST v1; a stale env override still pointing here is warned about.
RETIRED_V1_HOST = "rest.runpod.io"

logger = logging.getLogger(__name__)

# A volume listing is a quick management call; bound it so a hung RunPod API
# surfaces as a 502 rather than holding the request open. Separate from the
# status endpoint's probe budget — this is a resource fetch, not a health probe.
VOLUME_REQUEST_TIMEOUT = 10.0


class VolumeInfoResponse(BaseModel):
    """Metadata for the configured RunPod Network Volume.

    ``used_gb`` is optional because RunPod's REST API reports allocated ``size``
    but not live usage; it stays ``None`` until/unless the API exposes it.
    """

    id: str
    name: str
    size_gb: int
    used_gb: int | None = None
    region: str
    # ``True`` means "the configured volume was found on RunPod". RunPod's REST API
    # does not report a per-volume health/degraded state, so this is the only
    # signal available today; the field is kept for forward-compatibility.
    available: bool


class VolumeNotConfiguredError(Exception):
    """RunPod credentials or the network volume id are not configured (→ 503)."""


class VolumeNotFoundError(Exception):
    """The configured volume id was not returned by RunPod's API (→ 404)."""


class VolumeUpstreamError(Exception):
    """RunPod's API was unreachable or returned an error response (→ 502)."""


async def get_remote_volume(settings: ApiSettings) -> VolumeInfoResponse:
    """Fetch the configured Network Volume's metadata from RunPod.

    Raises :class:`VolumeNotConfiguredError` when the API key or volume id is
    unset (no HTTP call is made), :class:`VolumeUpstreamError` when RunPod is
    unreachable or returns a non-2xx other than 404, and :class:`VolumeNotFoundError`
    when RunPod answers 404 for the configured id.
    """
    # Name only the field(s) actually missing so the remediation step is accurate
    # (an operator who set the key but not the volume id shouldn't be told to set both).
    missing = [
        name
        for name, value in (
            ("ACEMUSIC_API_RUNPOD_API_KEY", settings.runpod_api_key),
            ("ACEMUSIC_API_RUNPOD_NETWORK_VOLUME_ID", settings.runpod_network_volume_id),
        )
        if not value
    ]
    if missing:
        raise VolumeNotConfiguredError(
            "RunPod is not configured: set " + " and ".join(missing) + " (run scripts/runpod-setup.py)."
        )
    api_key = settings.runpod_api_key
    volume_id = settings.runpod_network_volume_id

    if RETIRED_V1_HOST in settings.runpod_rest_base_url:
        logger.warning(
            "ACEMUSIC_API_RUNPOD_REST_BASE_URL points at RunPod REST v1 (%s), retired 2026-11-15; "
            "unset it or use https://api.runpod.io/v2.",
            settings.runpod_rest_base_url,
        )
    url = f"{settings.runpod_rest_base_url.rstrip('/')}{NETWORK_VOLUMES_PATH}/{quote(volume_id, safe='')}"
    headers = {"Authorization": f"Bearer {api_key}"}
    try:
        # raise_for_status + json() stay inside the context manager for unambiguous
        # lifetime (httpx has already buffered the body for a non-streaming GET).
        async with httpx.AsyncClient(timeout=VOLUME_REQUEST_TIMEOUT) as client:
            response = await client.get(url, headers=headers)
            if response.status_code == 404:
                raise VolumeNotFoundError(f"Network volume {volume_id!r} not found on RunPod.")
            response.raise_for_status()
            volume = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise VolumeUpstreamError(f"RunPod volume lookup failed: {exc}") from exc

    if not isinstance(volume, dict) or volume.get("id") != volume_id:
        raise VolumeUpstreamError("RunPod volume lookup returned an unexpected body.")

    return VolumeInfoResponse(
        id=str(volume.get("id")),
        name=str(volume.get("name", "")),
        size_gb=int(volume.get("size", 0)),
        used_gb=None,
        region=str(volume.get("dataCenter", "")),
        available=True,
    )
