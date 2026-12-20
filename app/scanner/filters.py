"""Market eligibility before and after order book measurement."""

from __future__ import annotations

import time

from .. import config
from ..config import Filters
from ..polymarket import (
    Market,
)
from .markets import Opportunity


def coarse_pass(m: Market, f: Filters) -> bool:
    """Cheap filter using only sampling-markets fields (no orderbook call)."""
    if m.effective_pool < f.min_lp_pool:  # total pool incl. sponsors
        return False
    if m.max_spread <= 0:  # no reward zone defined — can't qualify as LP
        return False
    if m.max_spread > f.max_spread:
        return False
    if m.min_size > f.max_min_shares:
        return False
    if m.price < f.min_price or m.price > f.max_price:
        return False
    if f.category and m.category != f.category:
        return False
    # Drop markets about to close — LPing into a market that resolves in
    # minutes/an hour is high risk (price gaps to 0/1, little time to earn).
    # end_date == 0 means unknown → keep (don't hide on missing data).
    if f.min_hours_to_close > 0 and m.end_date > 0:
        if (m.end_date - time.time()) < f.min_hours_to_close * 3600:
            return False
    # Duration group filter (single-select band by time-to-close).
    if f.term and not matches_term(f.term, m.end_date):
        return False
    return True


def matches_term(term: str, end_date: float, *, now: float | None = None) -> bool:
    """Whether a market's ``end_date`` falls in the given duration group.

    Unknown end dates (0) only match the open-ended group. Unknown term keys
    impose no filter (return True).
    """
    spec = config.TERMS.get(term)
    if spec is None:
        return True
    _, _, min_h, max_h = spec
    if end_date <= 0:  # unknown close time → only "open-ended"
        return term == "open"
    hours = (end_date - (now if now is not None else time.time())) / 3600.0
    if min_h is not None and hours < min_h:
        return False
    if max_h is not None and hours >= max_h:
        return False
    return True


# Competition crowdedness, least→most crowded. ``display_competition`` returns
# these labels; the index here is the ordinal the ``max_competition`` filter
# compares against. "n/a" (unmeasured) is deliberately absent — it's handled
# separately (excluded when the filter is on).
_COMP_CROWDEDNESS = {"None": 0, "Low": 1, "Mild": 2, "Medium": 3, "High": 4, "Intense": 5}
# Highest selectable ceiling for the user-facing filter (None..High). Intense as
# a ceiling would pass every measured market, so it's not offered — turn the
# filter off instead.
COMP_FILTER_MAX = 5


def passes_competition(o: Opportunity, max_competition: float) -> bool:
    """Whether ``o`` clears the user's competition ceiling.

    ``max_competition`` is an ordinal: 0 = off, else the inclusive crowdedness
    ceiling (1 → only None, 2 → ≤ Low, 3 → ≤ Mild, 4 → ≤ Medium, 5 → ≤ High).
    A market whose book was never fetched ("n/a") can't be confirmed uncrowded,
    so it is EXCLUDED whenever the filter is on — the user asked to see only
    low-competition markets, and the displayed top slice is always measured
    (the two-pass book fetch), so this drops mostly markets we'd never show.
    """
    if not max_competition or max_competition <= 0:
        return True
    idx = _COMP_CROWDEDNESS.get(o.display_competition)  # None for "n/a"
    if idx is None:
        return False
    return idx <= int(max_competition) - 1


def filter_opportunities(opps: list[Opportunity], f: Filters) -> list[Opportunity]:
    """Apply user filters to a pre-rated Opportunity list.

    Pure CPU — no API calls. This is the per-user half of the alert job:
    take the shared rated list and select what matches this user's settings.
    Mirrors coarse_pass + the fine (min_rating / min_expected_payout /
    max_competition) gates.
    """
    now = time.time()
    out: list[Opportunity] = []
    for o in opps:
        if o.pool < f.min_lp_pool:
            continue
        if o.max_spread <= 0 or o.max_spread > f.max_spread:
            continue
        if o.min_size > f.max_min_shares:
            continue
        if o.price < f.min_price or o.price > f.max_price:
            continue
        if f.category and o.category != f.category:
            continue
        if f.min_hours_to_close > 0 and o.end_date > 0:
            if (o.end_date - now) < f.min_hours_to_close * 3600:
                continue
        if f.term and not matches_term(f.term, o.end_date, now=now):
            continue
        if f.min_expected_payout > 0 and o.est_daily < f.min_expected_payout:
            continue
        if f.min_rating > 0 and o.rating < f.min_rating:
            continue
        if not passes_competition(o, f.max_competition):
            continue
        out.append(o)
    return out
