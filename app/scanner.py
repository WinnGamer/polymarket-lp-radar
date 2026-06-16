"""Scan + filter + score logic for the LP opportunity detector."""
from __future__ import annotations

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
    score: float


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


def score(pool: float, competition: float | None) -> float:
    """Opportunity score: reward pool per unit of existing competition.

    Higher = better. When competition is unknown, fall back to pool alone.
    """
    if competition is None:
        return pool
    return pool / max(competition, 1.0) * 1000.0


async def scan(pm: Polymarket, f: Filters) -> list[Opportunity]:
    markets = await pm.fetch_reward_markets()
    survivors = [m for m in markets if coarse_pass(m, f)]
    # Rank by pool first so the expensive book pass hits the most promising markets.
    survivors.sort(key=lambda m: m.pool, reverse=True)

    opportunities: list[Opportunity] = []
    for m in survivors[: config.MAX_BOOKS_PER_SCAN]:
        comp = await pm.competition_in_zone(m)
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
                score=score(m.pool, comp),
            )
        )
    opportunities.sort(key=lambda o: o.score, reverse=True)
    return opportunities
