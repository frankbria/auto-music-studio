"""Stage an editing job's source song where a RunPod worker can fetch it.

An editing job (extend, cover, repaint...) hands the engine its source song. On the local engine that is a path on
this host's disk; a RunPod worker can't read that, so for a job routed to RunPod the processor uploads each source to
the private R2 bucket the worker already delivers finished songs to, and passes the worker a presigned GET link that
lasts an hour (``docker/handler.py`` downloads it). Objects go under ``runpod/sources/<job id>/``, so the bucket's
1-day ``runpod/`` expiry backs up :meth:`SourceStager.cleanup`, which the processor runs however the job ends.

The credentials are the ``ACEMUSIC_API_STAGING_*`` settings: a token for that one bucket. Nothing here logs a link or
a key; a presigned link's query string is itself a credential.
"""

from __future__ import annotations

import logging
import os
import uuid
from pathlib import Path
from typing import Any

from ..settings import ApiSettings

logger = logging.getLogger(__name__)

#: How long the worker's link lasts. RunPod's own queue and a cold start come before the download, inside the
#: processor's 1200 s RunPod budget, so an hour leaves room without leaving a link alive for long.
LINK_SECONDS = 3600
PREFIX = "runpod/sources"


class StagingError(Exception):
    """A source song couldn't be staged for the worker."""


class SourceStager:
    """Uploads one job's source files and removes them again. One instance per job run."""

    def __init__(self, client: Any, bucket: str, job_id: str) -> None:
        self._client = client
        self._bucket = bucket
        self._job_id = job_id
        self._keys: list[str] = []

    @classmethod
    def from_settings(cls, settings: ApiSettings, job_id: str) -> SourceStager:
        import boto3  # the API image installs the s3 extra; imported here so local-only installs don't need it
        from botocore.config import Config

        client = boto3.client(
            "s3",
            # Path-style links (https://<endpoint host>/<bucket>/<key>), so their host is exactly the endpoint's: the
            # worker downloads only from that host (docker/handler.py).
            config=Config(s3={"addressing_style": "path"}),
            endpoint_url=settings.staging_endpoint_url,
            aws_access_key_id=settings.staging_access_key_id,
            aws_secret_access_key=settings.staging_secret_access_key,
            region_name="auto",
        )
        return cls(client, settings.staging_bucket or "", job_id)

    @property
    def keys(self) -> list[str]:
        return list(self._keys)

    def stage(self, path: str | os.PathLike[str]) -> str:
        """Upload ``path`` and return a presigned GET link for it."""
        ext = Path(path).suffix or ".wav"
        # A fresh name per run: a job the sweeper re-queues is staged again, never reading a half-removed object.
        key = f"{PREFIX}/{self._job_id}/{uuid.uuid4().hex}{ext}"
        try:
            with open(path, "rb") as body:
                self._client.put_object(Bucket=self._bucket, Key=key, Body=body)
            self._keys.append(key)
            return self._client.generate_presigned_url(
                "get_object", Params={"Bucket": self._bucket, "Key": key}, ExpiresIn=LINK_SECONDS
            )
        except Exception as exc:  # noqa: BLE001 - any upload failure means the worker can't get the song
            raise StagingError(f"Couldn't stage the source song for the GPU worker ({type(exc).__name__})") from None

    def delete(self, key: str) -> None:
        """Delete one staged object; raises if the store refuses (the staging self-test reports that)."""
        self._client.delete_object(Bucket=self._bucket, Key=key)
        if key in self._keys:
            self._keys.remove(key)

    def cleanup(self) -> None:
        """Delete every object this run staged. Never raises: the job's own outcome is what gets reported."""
        while self._keys:
            key = self._keys.pop()
            try:
                self._client.delete_object(Bucket=self._bucket, Key=key)
            except Exception:  # noqa: BLE001 - the bucket's 1-day expiry removes what this misses
                logger.exception("Couldn't delete staged source %s; the bucket's 1-day expiry will", key)
