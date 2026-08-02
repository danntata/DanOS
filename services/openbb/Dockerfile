# The AGPL boundary, made physical.
#
# OpenBB is AGPL-3.0. Its network clause reaches a MODIFIED version served over
# a network, and the safe, well-understood side of the derivative-work line is
# process separation. DanOS never imports openbb; tests/test_architecture.py
# fails the build on `import openbb` or `from openbb import`.
#
# So OpenBB lives here, in its own container, behind its own HTTP API, with no
# DanOS code in the image at all. Nothing in this file imports anything of ours
# and nothing of ours imports anything in it.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

# Build tooling for the wheels that have no manylinux build, then removed in the
# same layer so it is not in the shipped image.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && pip install --no-cache-dir "openbb[all]==4.4.1" uvicorn \
 && apt-get purge -y --auto-remove build-essential \
 && rm -rf /var/lib/apt/lists/*

# A NON-ROOT USER. This container talks to the public internet on every request,
# which makes it the most exposed thing in the compose file.
RUN useradd --create-home --uid 10001 openbb
USER openbb
WORKDIR /home/openbb

EXPOSE 6900

# `openbb-api` is the FastAPI surface the PRD names. Bound to 0.0.0.0 INSIDE the
# container only - the compose file does not publish the port, so it is
# reachable on the compose network and nowhere else.
CMD ["python", "-m", "openbb_core.api.rest_api"]
