# DanOS Mission Control.
#
# The lightest image in the stack: no torch, no Wine, no build step for the
# page. The whole UI is one self-contained document, so there is no npm layer
# and nothing to fetch at runtime.
#
# It connects with a READ-ONLY database role. The route table has no mutating
# verb (a test enforces that), and the grant is the second lock behind it.

FROM python:3.12-slim AS builder

COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

WORKDIR /build

# The whole workspace: uv resolves every member of [tool.uv.workspace], so a
# hand-picked subset breaks the moment a member is added - and breaks silently,
# because the previous image still starts.
COPY . .

RUN uv sync --package danos-dashboard --no-dev --no-editable

# ─────────────────────────────────────────────────────────────────────────────
FROM python:3.12-slim

COPY --from=builder /opt/venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Nothing here needs to write anything.
USER nobody

EXPOSE 8090

CMD ["python", "-m", "uvicorn", "danos_dashboard.app:app", \
     "--host", "0.0.0.0", "--port", "8090", "--no-server-header"]
