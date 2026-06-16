"""Scan + filter + score logic for the LP opportunity detector."""
from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass

from . import config
from .config import Filters
from .polymarket import Market, Polymarket

# --- LP Rating ------------------------------------------------------------
# A single 0–100 "how good is this LP play" score — our price/quality index,
# in the spirit of an HLTV Rating. It blends five signals:
#   • efficiency  — estimated daily return on the capital you must post
#   • earning     — absolute $/day on offer
#   • share       — how much of the pool you actually capture (low competition)
#   • spread_room — wider eligible band = easier/safer to stay qualified
#   • access      — low capital barrier (friendly to small bankrolls)
RATING_WEIGHTS = {
    "efficiency": 0.40,
    "earning": 0.24,
    "share": 0.18,
    "spread_room": 0.09,
    "access": 0.09,
}

# Tier thresholds (score -> (grade, emoji)).
RATING_TIERS = [
    (80.0, "S", "🔥"),
    (66.0, "A", "🟢"),
    (52.0, "B", "🔵"),
    (38.0, "C", "🟡"),
    (0.0, "D", "⚪"),
]


def _sat(x: float, k: float) -> float:
    """Smooth saturating curve 0..1 (≈0.63 at x==k), diminishing returns."""
    if k <= 0:
        return 0.0
    return 1.0 - math.exp(-max(x, 0.0) / k)


def compute_rating(pool: float, est_daily: float, min_size: float,
                   price: float, max_spread: float,
                   competition: float | None) -> float:
    """Composite 0–100 LP rating. Robust to unknown competition."""
    size = max(min_size, 1.0)
    capital = max(size * max(price, 0.0), 1.0)        # $ you must post (proxy)
    efficiency = _sat(est_daily / capital, 0.04)       # daily ROI on capital
    # A huge ROI on pennies isn't a real opportunity — dampen efficiency when
    # the absolute dollars on offer are tiny.
    efficiency *= 0.40 + 0.60 * _sat(est_daily, 40.0)
    earning = _sat(est_daily, 150.0)                   # absolute $/day power
    if competition is None:
        share = 0.5                                    # unknown crowding -> neutral
    else:
        share = size / (competition + size)            # your cut of the pool
    spread_room = min(max(max_spread, 0.0) / 5.0, 1.0)
    access = 1.0 - min(capital / 500.0, 1.0)
    score = (
        RATING_WEIGHTS["efficiency"] * efficiency
        + RATING_WEIGHTS["earning"] * earning
        + RATING_WEIGHTS["share"] * share
        + RATING_WEIGHTS["spread_room"] * spread_room
        + RATING_WEIGHTS["access"] * access
    )
    if competition is None:
        score *= 0.92                                  # small confidence discount
    return round(100.0 * score, 1)


def rating_tier(score: float) -> tuple[str, str]:
    """Return (grade, emoji) for a rating score."""
    for threshold, grade, emoji in RATING_TIERS:
        if score >= threshold:
            return grade, emoji
    return "D", "⚪"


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
    rating: float = 0.0  # composite 0–100 LP rating (see compute_rating)

    @property
    def display_spread(self) -> int:
        """Spread in whole cents, matching Polymarket's Rewards UI.

        The API returns e.g. 2.5 while the UI shows ±2¢ — it floors the value.
        The precise value is still used internally for the competition band.
        """
        return int(self.max_spread)

    @property
    def tier(self) -> str:
        return rating_tier(self.rating)[0]

    @property
    def tier_emoji(self) -> str:
        return rating_tier(self.rating)[1]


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


async def _ensure_competition(pm: Polymarket, candidates: list[Market],
                              comp_map: dict[str, float | None], limit: int) -> None:
    """Fetch orderbook competition for candidates missing it (capped).

    The shared cache only books the top markets *by raw pool*; markets that
    pass a user's filters but rank lower would otherwise show comp n/a and get
    an inflated estimate. We fill those in on demand (highest-pool first) so
    the ratings the user sees rest on real data. Results land in the shared
    comp_map, benefiting every user this cycle.
    """
    fetched = 0
    for m in sorted(candidates, key=lambda x: x.pool, reverse=True):
        if fetched >= limit:
            break
        if m.token_id_yes in comp_map:
            continue
        comp_map[m.token_id_yes] = await pm.competition_in_zone(m)
        fetched += 1


async def scan(pm: Polymarket, f: Filters) -> list[Opportunity]:
    """Return opportunities matching *f*, using the shared market cache."""
    markets, comp_map = await get_cached_markets(pm)

    candidates = [m for m in markets if coarse_pass(m, f)]
    # Make sure the markets we're about to rank have real competition data.
    await _ensure_competition(pm, candidates, comp_map, config.MAX_BOOKS_PER_SCAN)

    opportunities: list[Opportunity] = []
    for m in candidates:
        comp = comp_map.get(m.token_id_yes)
        if f.max_competition > 0 and comp is not None and comp > f.max_competition:
            continue
        est = estimate_daily(m.pool, comp, m.min_size)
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
                est_daily=est,
                rating=compute_rating(m.pool, est, m.min_size, m.price,
                                      m.max_spread, comp),
            )
        )
    opportunities.sort(key=lambda o: o.rating, reverse=True)
    return opportunities


async def scan_fresh(pm: Polymarket, f: Filters) -> list[Opportunity]:
    """Like scan() but always forces a fresh API fetch (used by /scan command)."""
    global _cache_ts
    _cache_ts = 0.0  # invalidate cache
    return await scan(pm, f)
