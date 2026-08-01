# DanOS forecast service.
#
# THE ONLY IMAGE IN THE STACK THAT CONTAINS TORCH, and the reason the lazy
# import in kronos.py is structural rather than tidy: the CPU-only wheel is
# ~200MB against the ~2.5GB CUDA default. On a $25-60/month box the GPU build is
# not merely wasteful, it does not fit.
#
# --extra-index-url with the CPU index must come BEFORE the Kronos install, or
# pip resolves torch from PyPI and silently pulls the CUDA build back in.

FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Build the venv AT ITS FINAL PATH. Copying a venv elsewhere leaves console
# script shebangs pointing at the build location.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /build

# The whole workspace, for the same reason as the config image: uv resolves
# every member of [tool.uv.workspace], so a hand-picked subset breaks the moment
# a member is added - and breaks invisibly, because the old image still starts.
COPY . .

RUN uv sync --package danos-forecast --no-dev --no-editable

# git is needed to fetch Kronos, which publishes no wheel.
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/*

# torch is NOT a workspace dependency (see services/forecast/pyproject.toml), so
# it is installed here, into the same venv, from the CPU-only index.
RUN /opt/venv/bin/pip install --no-cache-dir \
        --index-url https://download.pytorch.org/whl/cpu torch \
 && /opt/venv/bin/pip install --no-cache-dir \
        pandas numpy huggingface_hub safetensors einops

# The Kronos package itself. NO `|| true` here: a build that half-succeeds
# produces an image which starts, reports healthy, and then refuses every
# forecast at runtime. Failing the build is the cheaper failure.
ARG KRONOS_REF=master
RUN /opt/venv/bin/pip install --no-cache-dir --no-deps \
        "git+https://github.com/shiyu-coder/Kronos@${KRONOS_REF}"

# Prove the adapter can actually reach its dependency, at BUILD time. Without
# this the first evidence of a broken install is a stale desk in production.
RUN /opt/venv/bin/python -c "import torch, pandas; from model import KronosPredictor; print('kronos import ok')"

# ─────────────────────────────────────────────────────────────────────────────
FROM python:3.12-slim

# git and the apt lists stay in the builder; the runtime image carries only the
# finished venv.
COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    # Keep torch to one thread. The box is small and the forecast loop is
    # already sequential across symbols; oversubscribing makes it slower, not
    # faster, and starves the desk of CPU at exactly the wrong moment.
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    TORCH_NUM_THREADS=1 \
    # Model weights live on a mounted volume so a rebuild does not re-download
    # them, and so the download happens once, visibly, at first start.
    HF_HOME=/models

RUN mkdir -p /models && chmod 777 /models

# The HTTP surface the runner calls. `python -m danos_forecast` still runs the
# startup self-benchmark and is worth running once on a new box: a non-zero exit
# means the machine cannot scan the universe inside one cadence.
#
# /health says the process answers. /ready says the MODEL is loaded - compose
# waits on the second, because a container that accepts forecast requests it
# cannot serve just relocates the failure to the runner a tick later.
CMD ["python", "-m", "uvicorn", "danos_forecast.app:app", \
     "--host", "0.0.0.0", "--port", "8083", "--no-server-header"]
