# ACE-Step-1.5 worker image (US-11.3).
#
# Runs in two modes from a single image:
#   - Pod / standalone API server (default): serves the ACE-Step REST API on :8001.
#   - RunPod serverless worker: override the CMD to `python /app/handler.py`.
#
# Model weights are NOT baked in — they load at runtime from a RunPod Network Volume
# (models/.cache at the volume root). Pods mount it at /workspace; serverless endpoints
# always mount it at /runpod-volume, and handler.py switches HF_HOME to match (#799).
# Never create /runpod-volume in this image: handler.py takes its presence to mean the
# volume is attached, and fails every job when it's missing rather than downloading the
# models to container disk on each cold start.
# See model-deployment.md §3.3, §5.3. Keeping weights
# out of the image holds it under the 10GB target and lets every worker share one
# volume.
FROM pytorch/pytorch:2.11.0-cuda12.8-cudnn9-runtime

WORKDIR /app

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

# Load model weights from the Network Volume cache, never from the image (§5.3). This is
# the pod path; on serverless, handler.py uses /runpod-volume/models/.cache instead.
# Setting HF_HOME to any other value in the RunPod env overrides both (this exact value
# counts as unset, since it can't be told apart from this ENV).
ENV HF_HOME=/workspace/models/.cache

EXPOSE 8001

# Default: run the API server directly (used by pods and by the serverless handler,
# which spawns it as a subprocess).
#
# Serverless mode: override this CMD with `python /app/handler.py` (set as the
# endpoint/template start command — see model-deployment.md §5.3).
CMD ["uv", "run", "acestep-api"]
