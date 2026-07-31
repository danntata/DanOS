# DanOS config/vault service.
# It holds every credential the operator owns, so it gets the tightest container
# in the stack: read-only rootfs, no capabilities, no new privileges.

FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

# Build the venv AT ITS FINAL PATH. Copying a venv to a different path leaves the
# console-script shebangs pointing at the build location, and the container dies
# with "exec /opt/venv/bin/uvicorn: no such file or directory".
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /build
COPY pyproject.toml ./
COPY packages/contracts ./packages/contracts
COPY services/config ./services/config

RUN uv sync --no-dev --no-editable

# ─────────────────────────────────────────────────────────────────────────────
FROM python:3.12-slim

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# /data is bind/volume mounted by compose; compose also sets `user:` to the host
# uid that owns the master key, since a 0600 key cannot be read by an unrelated
# container uid.
RUN mkdir -p /data/vault /data/runtime && chmod 777 /data/vault /data/runtime

EXPOSE 8081

# `python -m uvicorn` rather than the console script: one less path assumption.
CMD ["python", "-m", "uvicorn", "danos_config.app:app", \
     "--host", "0.0.0.0", "--port", "8081", "--no-server-header"]
