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

# A NAMED PROVIDER SET, NOT `openbb[all]`.
#
# INSTALL THE META-PACKAGE, THEN REMOVE ONE EXTENSION, THEN REBUILD.
#
# Three things had to be learned the hard way here, and all three are load
# bearing:
#
#   openbb-cftc makes a BLOCKING NETWORK CALL IN ITS ROUTER LIFESPAN to build
#   a choice list. That endpoint answers 403 with an HTML body, so application
#   startup failed outright - one third party having a bad day took the entire
#   data fabric down.
#
#   Narrowing the extras cannot avoid it: cftc is a hard requirement of
#   `openbb` itself, not an `[all]` extra.
#
#   But dropping the meta-package and installing openbb-core plus named
#   providers gave an API with ZERO ROUTES. openbb-core serves; the
#   meta-package is what assembles the router. "Application startup complete"
#   on an API that answers 404 to everything is the quietest possible failure.
#
# So: install openbb, uninstall the one extension that will not start, and
# rebuild the static router registry so it is assembled WITHOUT it. pip will
# warn that a dependency is missing. That warning is the point being recorded.
#
# So the set is named, and each name is here because something asks for it:
#
#   yfinance  news and quotes, no key required
#   econdb    macro series, no key required
#   fred      the reference macro source; needs a free key in the vault, and
#             is simply absent until one is set rather than failing to boot
#
# Adding a provider is a deliberate act with a reason, which is the same rule
# the vault registry and the MCP grants follow.

# Build tooling for the wheels that have no manylinux build, then removed in the
# same layer so it is not in the shipped image.
RUN apt-get update \
 && apt-get install -y --no-install-recommends build-essential \
 && pip install --no-cache-dir uvicorn "openbb==4.4.1" \
 && pip uninstall -y openbb-cftc \
 && python -c "import openbb; openbb.build()" \
 && apt-get purge -y --auto-remove build-essential \
 && rm -rf /var/lib/apt/lists/*

# A NON-ROOT USER. This container talks to the public internet on every request,
# which makes it the most exposed thing in the compose file.
RUN useradd --create-home --uid 10001 openbb
USER openbb
WORKDIR /home/openbb

EXPOSE 6900

# UVICORN EXPLICITLY, with the host and port named.
#
# `python -m openbb_core.api.rest_api` binds 127.0.0.1:8000 - it logged
# "Application startup complete" and was unreachable from every other
# container, because loopback inside a container is that container alone. The
# healthcheck said "starting" and the data service saw connection refused.
#
# 0.0.0.0 is correct HERE and only because the port is NOT published: the
# container is reachable on the compose network and nowhere else, which is
# least privilege by topology rather than by an ACL someone has to maintain.
CMD ["uvicorn", "openbb_core.api.rest_api:app", \
     "--host", "0.0.0.0", "--port", "6900", "--no-access-log"]
