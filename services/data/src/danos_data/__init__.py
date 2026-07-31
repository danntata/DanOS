"""DanOS data service.

Fetches bars, writes them to TimescaleDB, and publishes POINTERS to Redis.
The bus carries an id and a few scalars; the 500-bar window lives in the
database and consumers fetch it by snapshot_id.
"""

from __future__ import annotations

__version__ = "0.1.0"
