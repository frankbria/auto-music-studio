"""ACE-Step on Modal: the backup song engine, used when RunPod has no worker (plan: missions/model-menu-and-editing/
modal-backup-plan.md). Deploy it with ``scripts/modal-deploy.sh <image tag>``.

It runs the published worker image (the one with the model weights built in, #927) as it is: Modal pulls it, so
nothing is built here. One function, ``generate(job_input, job_id)``, makes one song request and returns its clips'
bytes (``ams_songs_core.run_song``). Songs only: a stems or MIDI input is refused.

- GPUs: L4 or A10 (24 GB, as on RunPod), else L40S, in that order of preference.
- Scale to zero; at most 3 containers, as many as RunPod's workers.
- No retries: a retry would make (and pay for) the song twice. The API decides what a failure means.
- No secrets: the image needs none, and the result goes back to our API, which stores it.
- ACE-Step's server logs every caption and lyric, so the handler sends its output to a file in the container's temp
  folder, never to Modal's logs (docker/handler.py, ``server_output_path``; named here too, to be explicit).
"""

from __future__ import annotations

import os

import modal

APP_NAME = "ams-songs-backup"
#: The worker image, pinned by tag at deploy time (``scripts/modal-deploy.sh``).
IMAGE_TAG = os.environ.get("AMS_SONGS_IMAGE", "")

if modal.is_local() and not IMAGE_TAG:
    raise SystemExit("Set AMS_SONGS_IMAGE to the worker image tag to deploy, e.g. frankbria18/ace-step:sha-<commit>")

#: What the container needs, beyond the image's own settings (ACESTEP_BAKED_MODELS among them). The two models are
#: the ones the RunPod endpoint loads.
WORKER_ENV = {
    "ACESTEP_CONFIG_PATH": "acestep-v15-turbo",
    "ACESTEP_LM_MODEL_PATH": "acestep-5Hz-lm-1.7B",
    "ACESTEP_SERVER_OUTPUT": "/tmp/acestep-server.log",
}

image = modal.Image.from_registry(IMAGE_TAG or "unused-in-the-container").add_local_python_source("ams_songs_core")
app = modal.App(APP_NAME)


@app.function(
    image=image,
    env=WORKER_ENV,
    gpu=["L4", "A10", "L40S"],
    min_containers=0,
    max_containers=3,
    scaledown_window=120,
    startup_timeout=600,
    timeout=900,
    retries=0,
)
def generate(job_input: dict, job_id: str) -> dict:
    import ams_songs_core

    return ams_songs_core.run_song(job_input, job_id, ams_songs_core.load_worker())


@app.function(image=modal.Image.debian_slim(), max_containers=1, timeout=60, retries=0)
def generate_fails(job_input: dict, job_id: str) -> dict:
    """Always fails, for QA's refund check: the API is pointed at it for one song, then back (plan, section 5)."""
    return {"status": "failed", "error": "A deliberate failure, for the refund check.", "clips": []}
