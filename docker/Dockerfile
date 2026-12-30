# ACE-Step-1.5 worker image (US-11.3).
#
# Runs in two modes from a single image:
#   - Pod / standalone API server (default): serves the ACE-Step REST API on :8001.
#   - RunPod serverless worker: override the CMD to `python /app/handler.py`.
#
# The model weights (about 10 GB) are built into the image at /app/models/checkpoints, so a
# serverless worker needs no network volume and the endpoint can run in any data centre
# (29 Dec 2026, after a GPU shortage in the two data centres our volumes pinned us to).
# They are fetched at build time from one pinned Hugging Face revision and checked file by
# file against weights-manifest.json (size and SHA-256), so a changed upstream fails the
# build. handler.py serves songs from them and never downloads a model; an attached volume
# is ignored. Licences: licenses/WEIGHTS-NOTICE.md (ACE-Step MIT, Qwen3 Apache 2.0).
# Never create /runpod-volume in this image.
FROM pytorch/pytorch:2.11.0-cuda12.8-cudnn9-runtime

WORKDIR /app

# The weights come first, one layer per model, so they sit below everything that changes:
# a code or dependency change rebuilds and re-pushes only the layers after these, and a
# worker host that already has them pulls only the small layers on top.
COPY fetch_weights.py weights-manifest.json /app/models/
RUN python /app/models/fetch_weights.py fetch /app/models/checkpoints acestep-v15-turbo
RUN python /app/models/fetch_weights.py fetch /app/models/checkpoints acestep-5Hz-lm-1.7B
RUN python /app/models/fetch_weights.py fetch /app/models/checkpoints Qwen3-Embedding-0.6B vae ""
COPY licenses/ /app/models/licenses/

# System dependencies: git to clone the model repo at build time; ffmpeg because
# ACE-Step writes mp3 (and opus/aac) by running the ffmpeg program, and without it
# those saves fail.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# uv drives ACE-Step's Python environment (matches local deployment in §2.3). It's copied
# in from Astral's image, pinned by version and digest, rather than pip-installed: the
# base image's Python is marked externally managed (PEP 668), so a plain `pip install`
# fails the build.
COPY --from=ghcr.io/astral-sh/uv:0.14.0@sha256:63f073253f2826c7776cfd6072c08003422c4ada0ed87c7edc734ad2358f2c7f /uv /uvx /bin/

# Clone the ACE-Step-1.5 fork and install its dependencies. The code lives in the
# image; only the weights come from the Network Volume.
RUN git clone https://github.com/frankbria/ACE-Step-1.5.git /app/ACE-Step-1.5

WORKDIR /app/ACE-Step-1.5
RUN uv venv && uv sync

# Serverless extras: the RunPod SDK, httpx for the handler's API proxy (httpx is the
# HTTP client used throughout the platform), and boto3 so the handler can upload
# generated clips to S3 and return presigned URLs the platform can fetch (US-11.x).
# They go into the system Python that runs `python /app/handler.py`, not ACE-Step's venv;
# the container is isolated, so overriding the externally-managed marker is safe here.
RUN uv pip install --system --break-system-packages --no-cache runpod httpx boto3

# Stems and MIDI (extract.py, run by the handler as its own program): demucs separates, basic-pitch transcribes with
# its ONNX model. They go into the same system Python, on the base image's torch: the constraints pin torch (and
# torchaudio, when the base has it) to the versions already installed, so nothing here replaces the CUDA build.
# basic-pitch asks for TensorFlow on Linux but runs without it; the override drops it, as pyproject.toml does (#597).
# setuptools<82 keeps pkg_resources, which basic-pitch's resampy imports.
RUN python -c "import importlib.metadata as m; [print(f'{p}=={m.version(p)}') for p in ('torch', 'torchaudio') if any(d.metadata['Name'] == p for d in m.distributions())]" > /tmp/extract-constraints.txt \
    && echo "tensorflow; python_version < '3'" > /tmp/extract-overrides.txt \
    && uv pip install --system --break-system-packages --no-cache \
        --constraint /tmp/extract-constraints.txt --override /tmp/extract-overrides.txt \
        demucs==4.0.1 basic-pitch==0.4.0 onnxruntime soundfile librosa mido "setuptools<82" \
    && rm /tmp/extract-constraints.txt /tmp/extract-overrides.txt

# The separation model's weights (htdemucs, about 80 MB) are built into the image, so a cold worker doesn't download
# them on its first stems job.
ENV TORCH_HOME=/app/models/torch
RUN python -c "from demucs.pretrained import get_model; get_model('htdemucs')"

# Serverless handler (bridges RunPod events to the local ACE-Step API) and the stems / MIDI program.
COPY handler.py /app/handler.py
COPY extract.py /app/extract.py

# The serverless handler loads the baked weights: it points HF_HOME at /app/models/.cache and ACE-Step's checkpoints
# folder at /app/models/checkpoints beside it. Setting ACESTEP_BAKED_MODELS to empty in the endpoint's settings goes
# back to the network volume (the rollback path, with a volume attached).
ENV ACESTEP_BAKED_MODELS=/app/models
# The plain pod server's cache, on a pod's /workspace volume; the serverless handler doesn't use it.
ENV HF_HOME=/workspace/models/.cache

EXPOSE 8001

# Default: run the API server directly (used by pods and by the serverless handler,
# which spawns it as a subprocess).
#
# Serverless mode: override this CMD with `python /app/handler.py` (set as the
# endpoint/template start command — see model-deployment.md §5.3).
CMD ["uv", "run", "acestep-api"]
