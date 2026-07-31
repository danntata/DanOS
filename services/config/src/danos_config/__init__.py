"""DanOS credential vault.

The only ingress for secrets in the entire system. Not compose, not repo env
vars, not chat. Encrypted at rest, write-only over HTTP, redacted at every writer.
"""

from __future__ import annotations

__version__ = "0.1.0"
