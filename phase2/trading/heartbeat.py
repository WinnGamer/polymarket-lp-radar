"""REST heartbeat for open maker orders."""

from __future__ import annotations

import asyncio
from typing import Any


async def maintain_heartbeat(
    client: Any, interval: float, stop: asyncio.Event, ready: asyncio.Event | None = None
) -> None:
    """Preserve the server heartbeat chain until the owning operation stops."""
    heartbeat_id = ""
    while not stop.is_set():
        response = await asyncio.to_thread(client.post_heartbeat, heartbeat_id)
        heartbeat_id = str(response.get("heartbeat_id") or "") if isinstance(response, dict) else ""
        if not heartbeat_id:
            raise RuntimeError("heartbeat rejected")
        if ready is not None:
            ready.set()
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
