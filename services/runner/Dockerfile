# DanOS runner: the tick.
#
# Deliberately light. No torch, no model, no Wine - it asks the forecast
# container for forecasts over HTTP precisely so this image stays small enough
# to restart in a second on a cheap box.

FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /build
COPY . .
RUN uv sync --package danos-runner --no-dev --no-editable

# ─────────────────────────────────────────────────────────────────────────────
FROM python:3.12-slim

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Runs as the uid that owns the 0600 master key, same as the vault. bootstrap.sh
# pins DANOS_UID; the key cannot be read by an unrelated container uid, and
# loosening it would defeat the permission check the vault enforces.
CMD ["python", "-m", "danos_runner"]
