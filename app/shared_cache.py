"""Best-effort Redis JSON cache for public detector data.

This module is intentionally unsuitable for signing, balances, orders, fills,
or any Phase 2 decision.  Redis improves restart/multi-process behaviour for
public market metadata only; a failure is always a cache miss.
"""
from __future__ import annotations

import json
import logging
from typing import Any

from . import config

log = logging.getLogger("lpradar.shared_cache")


class SharedCache:
    """Optional Redis cache that degrades to no-op when unavailable."""

    def __init__(self, url: str = "", prefix: str = "") -> None:
        self.url = url or config.CACHE_REDIS_URL
        self.prefix = prefix or config.CACHE_REDIS_PREFIX
        self._client: Any = None
        self._unavailable_logged = False

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    async def _redis(self) -> Any | None:
        if not self.enabled:
            return None
        if self._client is None:
            try:
                import redis.asyncio as redis
                self._client = redis.from_url(self.url, decode_responses=True)
            except Exception:  # noqa: BLE001 - missing/broken optional backend = miss
                self._warn_unavailable()
                return None
        return self._client

    def _key(self, key: str) -> str:
        return f"{self.prefix}:{key}"

    def _warn_unavailable(self) -> None:
        if not self._unavailable_logged:
            log.warning("shared Redis cache unavailable; using local cache")
            self._unavailable_logged = True

    async def get(self, key: str) -> dict[str, Any] | None:
        client = await self._redis()
        if client is None:
            return None
        try:
            raw = await client.get(self._key(key))
            if not raw:
                return None
            value = json.loads(raw)
            return value if isinstance(value, dict) else None
        except Exception:  # noqa: BLE001 - a cache error must never stop scans
            self._warn_unavailable()
            return None

    async def set(self, key: str, value: dict[str, Any], ttl_sec: int) -> None:
        client = await self._redis()
        if client is None:
            return
        try:
            await client.set(self._key(key), json.dumps(value, separators=(",", ":")),
                             ex=max(1, int(ttl_sec)))
        except Exception:  # noqa: BLE001 - a cache error must never stop scans
            self._warn_unavailable()


_shared_cache: SharedCache | None = None


def shared_cache() -> SharedCache:
    global _shared_cache
    if _shared_cache is None:
        _shared_cache = SharedCache()
    return _shared_cache
