"""Ranked market data and event presentation."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass

from .. import config
from ..polymarket import (
    Polymarket,
)
from .rating import rating_tier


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
    category: str = ""  # canonical top-level category
    event_title: str = ""  # parent event title (for the /rewards deep-link)
    event_slug: str = ""  # parent event slug (for a clean /event link)
    end_date: float = 0.0  # market close time, epoch seconds (0 = unknown)
    # Polymarket's own market_competitiveness value (None when the rewards
    # overlay wasn't available). Logged for empirical comparison against our
    # orderbook-derived `competition`; not yet used in the rating.
    api_competition: float | None = None
    remaining_reward: float | None = None  # remaining budget, fixed-budget programs
    book_spread: float | None = None  # live top-of-book spread, price units (display-only)
    book_state: str | None = None  # two_sided/bid_only/ask_only/empty (None=not fetched)
    volume_24hr: float | None = None  # 24h traded volume USD (None=unknown; drives volume guard)
    created_at: float = 0.0  # market creation time, epoch (0=unknown; grants zero-volume grace)

    @property
    def hours_to_close(self) -> float | None:
        """Hours until the market closes (None when the close time is unknown)."""
        if self.end_date <= 0:
            return None
        return (self.end_date - time.time()) / 3600.0

    @property
    def display_spread(self) -> int:
        """Spread in whole cents, matching Polymarket's Rewards UI.

        The API returns e.g. 2.5 while the UI shows ±2¢ — it floors the value.
        The precise value is still used internally for the competition band.
        """
        return int(self.max_spread)

    @property
    def display_competition(self) -> str:
        """Competition label for UI.

        Priority order (best → worst opportunity):
        * "n/a"    — book not fetched; rating uses cautious baseline
        * "Low"    — small depth in zone (<= COMP_LOW_X × min_size) — market active, uncrowded
        * "None"   — nothing rests in the reward zone (competition == 0)
        * "Mild"   — light depth (<= COMP_MILD_X × min_size)
        * "Medium" — moderate depth (<= COMP_MEDIUM_X × min_size)
        * "High"   — substantial depth (<= COMP_HIGH_X × min_size)
        * "Intense"— crowded zone (> COMP_HIGH_X × min_size)
        """
        if self.competition is None:
            return "n/a"
        if self.competition <= 0:
            return "None"
        size = max(self.min_size, 1.0)
        x = self.competition / size
        if x <= config.COMP_LOW_X:
            return "Low"
        if x <= config.COMP_MILD_X:
            return "Mild"
        if x <= config.COMP_MEDIUM_X:
            return "Medium"
        if x <= config.COMP_HIGH_X:
            return "High"
        return "Intense"

    @property
    def tier(self) -> str:
        return rating_tier(self.rating)[0]

    @property
    def tier_emoji(self) -> str:
        return rating_tier(self.rating)[1]


async def enrich_events(pm: Polymarket, opps: list[Opportunity]) -> None:
    """Fill event_title/event_slug for a (small) list of opportunities.

    Called only on the handful of cards we're about to render, so the extra
    Gamma lookups are cheap. Runs concurrently behind the same semaphore.
    """
    if not opps:
        return
    sem = asyncio.Semaphore(config.BOOK_CONCURRENCY)

    async def one(o: Opportunity) -> None:
        async with sem:
            title, eslug = await pm.event_info(o.slug)
            o.event_title, o.event_slug = title, eslug

    await asyncio.gather(*(one(o) for o in opps))


def dedupe_by_event(opps: list[Opportunity]) -> list[Opportunity]:
    """Keep only the single best-rated opportunity per parent event.

    A hot match/event spawns many reward sub-markets (halves, totals, exact
    score, map winners, …). Without this the top-N floods with several rows of
    the *same* event, hiding genuinely different opportunities. We keep the
    highest-rated sub-market per event so the shown top-N spans distinct
    events — a true "best across all variants". Requires event_slug to be
    populated (via enrich_events); falls back to the market slug otherwise.
    Input is assumed already sorted by rating desc.
    """
    seen: set[str] = set()
    out: list[Opportunity] = []
    for o in opps:
        key = o.event_slug or o.slug or o.condition_id
        if key in seen:
            continue
        seen.add(key)
        out.append(o)
    return out
