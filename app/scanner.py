"""Scan + filter + score logic for the LP opportunity detector."""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from . import config
from .config import Filters
from .polymarket import Market, Polymarket


@dataclass
class Opportunity:
    condition_id: str
    question: str
    slug: str
    pool: float
    max_spread: float
    min_size: float
    price: float
    competition: float | None
    est_daily: float  # estimated $/day earnings placing the min qualifying size

    @property
    def display_spread(self) -> int:
        """Spread in whole cents, matching Polymarket's Rewards UI.

        The API returns e.g. 2.5 while the UI shows ±2¢ — it floors the value.
        The precise value is still used internally for the competition band.
        """
        return int(self.max_spread)


def coarse_pass(m: Market, f: Filters) -> bool:
    """Cheap filter using only sampling-markets fields (no orderbook call)."""
    if m.pool < f.min_lp_pool:
        return False
    if m.max_spread > f.max_spread:
        return False
    if m.min_size > f.max_min_shares:
        return False
    if m.price < f.min_price or m.price > f.max_price:
        return False
    return True


def estimate_daily(pool: float, competition: float | None, min_size: float) -> float:
    """Estimated $/day you'd earn placing the minimum qualifying size.

    LP rewards are split pro-rata among shares resting in the reward zone, so
    if you add ``min_size`` shares to a market that already has ``competition``
    shares, your cut of the daily pool is roughly::

        pool * min_size / (competition + min_size)

    This is bounded by ``pool`` (you can't earn more than the whole pool), it
    is a real dollar figure, and it naturally favours high-pool / low-competition
    markets. When competition is unknown (orderbook not fetched), we optimistically
    assume the full pool. ``min_size`` of 0 is treated as 1 share to avoid div-by-zero.
    """
    size = max(min_size, 1.0)
    if competition is None:
        return pool
    return pool * size / (competition + size)


# ---------------------------------------------------------------------------
# Market cache — fetched once per alert cycle, shared across all users
# ---------------------------------------------------------------------------

_cached_markets: list[Market] = []
_cache_competition: dict[str, float | None] = {}  # token_id -> competition
_cache_ts: float = 0.0
_cache_lock: asyncio.Lock | None = None


def _get_lock() -> asyncio.Lock:
    global _cache_lock
    if _cache_lock is None:
        _cache_lock = asyncio.Lock()
    return _cache_lock


async def _refresh_cache(pm: Polymarket) -> None:
    """Fetch all reward markets and their orderbook competition scores.

    Results are stored in module-level cache so multiple users in the same
    alert cycle share a single API sweep rather than each triggering one.
    """
    global _cached_markets, _cache_competition, _cache_ts

    markets = await pm.fetch_reward_markets()
    # Sort by pool descending so the expensive book pass hits the most
    # promising markets first.
    markets.sort(key=lambda m: m.pool, reverse=True)

    comp: dict[str, float | None] = {}
    for m in markets[: config.MAX_BOOKS_PER_SCAN]:
        comp[m.token_id_yes] = await pm.competition_in_zone(m)

    _cached_markets = markets
    _cache_competition = comp
    _cache_ts = time.monotonic()


async def get_cached_markets(pm: Polymarket) -> tuple[list[Market], dict[str, float | None]]:
    """Return (markets, competition_map), refreshing if the cache is stale."""
    global _cache_ts
    lock = _get_lock()
    async with lock:
        if time.monotonic() - _cache_ts > config.SCAN_INTERVAL_SEC * 0.9:
            await _refresh_cache(pm)
    return _cached_markets, _cache_competition


async def scan(pm: Polymarket, f: Filters) -> list[Opportunity]:
    """Return opportunities matching *f*, using the shared market cache."""
    markets, comp_map = await get_cached_markets(pm)

    opportunities: list[Opportunity] = []
    for m in markets:
        if not coarse_pass(m, f):
            continue
        comp = comp_map.get(m.token_id_yes)
        if f.max_competition > 0 and comp is not None and comp > f.max_competition:
            continue
        opportunities.append(
            Opportunity(
                condition_id=m.condition_id,
                question=m.question,
                slug=m.slug,
                pool=m.pool,
                max_spread=m.max_spread,
                min_size=m.min_size,
                price=m.price,
                competition=comp,
                est_daily=estimate_daily(m.pool, comp, m.min_size),
            )
        )
    opportunities.sort(key=lambda o: o.est_daily, reverse=True)
    return opportunities


async def scan_fresh(pm: Polymarket, f: Filters) -> list[Opportunity]:
    """Like scan() but always forces a fresh API fetch (used by /scan command)."""
    global _cache_ts
    _cache_ts = 0.0  # invalidate cache
    return await scan(pm, f)
