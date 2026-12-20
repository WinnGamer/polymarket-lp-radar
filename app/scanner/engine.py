"""Two-pass scan and cached ranking orchestration."""

from __future__ import annotations

from .. import config
from ..config import Filters
from ..polymarket import (
    Market,
    Polymarket,
)
from . import cache
from .cache import _ensure_competition, _gather_competition, get_cached_markets
from .competition import estimate_daily
from .filters import coarse_pass, passes_competition
from .markets import Opportunity
from .rating import build_sibling_counts, compute_rating


def _build_opportunity(
    m: Market, comp_map: dict[str, float | None], sibling_counts: dict[str, int] | None = None
) -> Opportunity:
    comp = comp_map.get(m.token_id_yes)
    pool = m.effective_pool
    est = estimate_daily(pool, comp, m.min_size)
    sib = (
        (sibling_counts or {}).get(m.neg_risk_market_id)
        if m.neg_risk and m.neg_risk_market_id
        else None
    )
    return Opportunity(
        condition_id=m.condition_id,
        question=m.question,
        slug=m.slug,
        pool=pool,
        max_spread=m.max_spread,
        min_size=m.min_size,
        price=m.price,
        competition=comp,
        est_daily=est,
        rating=compute_rating(
            pool,
            est,
            m.min_size,
            m.price,
            m.max_spread,
            comp,
            m.end_date,
            m.book_spread,
            m.volume_24hr,
            m.created_at,
            m.best_bid,
            m.best_ask,
            m.question,
            sib,
        ),
        category=m.category,
        end_date=m.end_date,
        api_competition=m.api_competition,
        remaining_reward=m.remaining_reward,
        book_spread=m.book_spread,
        book_state=m.book_state,
        volume_24hr=m.volume_24hr,
        created_at=m.created_at,
    )


async def _refine_top(
    pm: Polymarket,
    opps: list[Opportunity],
    by_cond: dict[str, Market],
    comp_map: dict[str, float | None],
    sibling_counts: dict[str, int],
) -> None:
    """Measure previously unseen books in the ranked head and update ratings."""
    # Second pass: fill competition for unmeasured markets in the global top
    # slice (by rating), so the cards we display aren't stuck on the n/a baseline.
    head_unmeasured = [
        by_cond[o.condition_id]
        for o in opps[: config.MAX_BOOKS_PER_SCAN]
        if o.competition is None and o.condition_id in by_cond
    ]
    if head_unmeasured:
        comp_map.update(await _gather_competition(pm, head_unmeasured))
        for o in opps:
            if o.competition is not None:
                continue
            m = by_cond.get(o.condition_id)
            if m is None or comp_map.get(m.token_id_yes) is None:
                continue
            comp = comp_map[m.token_id_yes]
            o.competition = comp
            o.book_spread = m.book_spread  # measured in the same second pass
            o.book_state = m.book_state
            o.est_daily = estimate_daily(m.effective_pool, comp, m.min_size)
            sib = (
                sibling_counts.get(m.neg_risk_market_id)
                if m.neg_risk and m.neg_risk_market_id
                else None
            )
            o.rating = compute_rating(
                m.effective_pool,
                o.est_daily,
                m.min_size,
                m.price,
                m.max_spread,
                comp,
                m.end_date,
                m.book_spread,
                m.volume_24hr,
                m.created_at,
                m.best_bid,
                m.best_ask,
                m.question,
                sib,
            )
        opps.sort(key=lambda o: o.rating, reverse=True)


async def scan_rated(pm: Polymarket) -> list[Opportunity]:
    """Return a pre-rated Opportunity list for ALL reward markets.

    Built once per market-cache generation.
    The alert board and profitability monitor share this snapshot.
    """

    version, ready, markets_snap, comp_map = await cache.ranking_snapshot(pm)
    if ready:
        return ready

    by_cond = {m.condition_id: m for m in markets_snap}
    sibling_counts = build_sibling_counts(markets_snap)
    opps = [_build_opportunity(m, comp_map, sibling_counts) for m in markets_snap]
    opps.sort(key=lambda o: o.rating, reverse=True)

    await _refine_top(pm, opps, by_cond, comp_map, sibling_counts)

    await cache.publish_ranking(version, opps)
    return opps


async def scan(pm: Polymarket, f: Filters, *, max_age: float | None = None) -> list[Opportunity]:
    """Return opportunities matching *f*, using the shared market cache.

    ``max_age`` optionally tightens the accepted orderbook age; market metadata
    continues to follow ``MARKET_CACHE_TTL_SEC`` (see get_cached_markets).
    """
    markets, comp_map = await get_cached_markets(pm, max_age)

    candidates = [m for m in markets if coarse_pass(m, f)]
    by_cond = {m.condition_id: m for m in candidates}
    # Sibling counts are built from the FULL unfiltered market universe, not
    # just this user's filtered candidates — the structural fact of "how many
    # siblings share this neg-risk pool" shouldn't vary with one user's filter
    # settings (e.g. a category filter hiding most siblings would otherwise
    # undercount the real competition).
    sibling_counts = build_sibling_counts(markets)
    # First pass: book the highest-pool candidates so the bulk of the ranking
    # rests on real data.
    await _ensure_competition(pm, candidates, comp_map, config.MAX_BOOKS_PER_SCAN)

    opportunities = [_build_opportunity(m, comp_map, sibling_counts) for m in candidates]
    opportunities.sort(key=lambda o: o.rating, reverse=True)
    await _refine_top(pm, opportunities, by_cond, comp_map, sibling_counts)

    if f.min_expected_payout > 0:
        opportunities = [o for o in opportunities if o.est_daily >= f.min_expected_payout]
    if f.min_rating > 0:
        opportunities = [o for o in opportunities if o.rating >= f.min_rating]
    # Competition ceiling runs LAST, after the two-pass book measurement, so the
    # markets we'd actually show have a real label (not the n/a baseline).
    if f.max_competition > 0:
        opportunities = [o for o in opportunities if passes_competition(o, f.max_competition)]
    return opportunities


async def scan_fresh(pm: Polymarket, f: Filters) -> list[Opportunity]:
    """Like scan() but biased toward fresh data (used by the /scan button).

    Refreshes the live book unless it is younger than SCAN_FRESH_MIN_AGE_SEC.
    Market metadata keeps its separate 1-3 minute TTL, so rapid re-scans do
    not each force a full ~7k-market sweep.
    """
    return await scan(pm, f, max_age=config.SCAN_FRESH_MIN_AGE_SEC)
