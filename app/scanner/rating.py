"""Pure LP scoring rules, quality factors and rating tiers."""

from __future__ import annotations

import math
import time

from .. import config
from ..categories import is_geo_risk
from ..polymarket import (
    Market,
)
from .competition import capture_share

# --- LP Rating ------------------------------------------------------------
# A single 0–100 "how good is this LP play" score. It blends six signals,
# kept as orthogonal as possible so each weight means what it says:
#   • efficiency    — estimated daily return on the capital you must post
#   • earning       — size of the daily reward pool (the prize, before your cut)
#   • share         — how much of that pool you actually capture (low competition)
#   • spread_room   — wider eligible band = easier/safer to stay qualified
#   • access        — low capital barrier (friendly to small bankrolls), gated by
#                     real earnings so trivial pools don't score for free
#   • size_priority — direct, monotonic preference for a LOWER min_size, on top
#                     of what `access`/`efficiency` already give it through the
#                     capital proxy. Those two only discount min_size's effect
#                     via a saturating capital term, which barely separates
#                     small sizes (20 vs 50 vs 100 shares differ by a few
#                     points) and can even let a BIGGER min_size rate higher
#                     when it captures a bigger absolute slice of a fixed
#                     amount of competition (earning more than offsets the
#                     smaller access score). size_priority fixes that: a
#                     smooth, strictly decreasing 0..1 curve of min_size alone,
#                     so "fewer shares required" is rewarded directly and
#                     can't be outweighed by a bigger pool/earning that happens
#                     to come with a bigger min_size.
#
# efficiency and earning are both multiplied by a horizon weight (0..1) so
# markets closing in hours rank below equally-attractive long-running ones.
RATING_WEIGHTS = {
    "efficiency": 0.36,
    "earning": 0.20,
    "share": 0.18,
    "spread_room": 0.09,
    "access": 0.05,
    "size_priority": 0.12,
}

# Bump this whenever compute_rating's formula/guards/constants change. It's
# logged with every scan_log snapshot so the offline analysis can tell which
# rows were produced by which formula epoch — a rating change makes older rows a
# different baseline, and mixing them would corrupt any calibration. Filter to
# the latest version when tuning. Date = the day this formula epoch stabilised.
RATING_FORMULA_VERSION = "2026-07-12"

# Tier thresholds (score -> (grade, emoji)).
RATING_TIERS = [
    (80.0, "S", "🔥"),
    (66.0, "A", "🟢"),
    (52.0, "B", "🔵"),
    (38.0, "C", "🟡"),
    (0.0, "D", "⚪"),
]

# horizon_weight saturates at this many days — beyond it there's no bonus.
_HORIZON_SAT_DAYS = 3.0
# Markets with unknown end_date get this neutral weight.
_HORIZON_UNKNOWN = 0.85


def _sat(x: float, k: float) -> float:
    """Smooth saturating curve 0..1 (≈0.63 at x==k), diminishing returns."""
    if k <= 0:
        return 0.0
    return 1.0 - math.exp(-max(x, 0.0) / k)


def _horizon_weight(end_date: float, *, now: float | None = None) -> float:
    """Time-remaining factor (0..1) applied to earnings-based rating components.

    A market closing in minutes has near-zero time to accumulate rewards —
    even a fat daily pool is almost worthless. Markets with 7+ days remaining
    receive no penalty; the curve tapers smoothly toward 0 as close-time nears.
    Unknown end dates get a small discount vs. a confirmed long-running market.
    """
    if end_date <= 0:
        return _HORIZON_UNKNOWN
    t = now if now is not None else time.time()
    days = max((end_date - t) / 86400.0, 0.0)
    return _sat(days, _HORIZON_SAT_DAYS)


def payout_gate(est_daily: float) -> float:
    """0..1 multiplier encoding Polymarket's $1/day minimum-payout rule.

    Rewards below ``MIN_PAYOUT_PER_DAY`` are not paid out at all, so a market
    where your realistic daily earnings fall under the floor is worth $0 to an
    LP regardless of how big the headline pool is. The gate is 0 at/under the
    floor and ramps linearly to 1.0 at ``PAYOUT_FULL_MULT × floor`` — so right
    above the cliff, "how much you can actually earn" dominates the ranking
    (a market paying $2/day outranks one paying $1.20/day). Floor ≤ 0 disables it.
    """
    lo = config.MIN_PAYOUT_PER_DAY
    if lo <= 0:
        return 1.0
    hi = lo * max(config.PAYOUT_FULL_MULT, 1.0)
    if est_daily <= lo:
        return 0.0
    if est_daily >= hi:
        return 1.0
    return (est_daily - lo) / (hi - lo)


def price_quality(price: float) -> float:
    """0..1 factor rewarding centred (≈50/50) markets over extreme-priced ones.

    A coin-flip market (price near 0.50) is the better LP play: two-sided
    quoting is symmetric, inventory risk is balanced, and the price sits far
    from the 0/1 boundary where a resolution gap wipes a resting position.
    Extreme prices (a cheap <0.10 longshot or a >0.90 near-certainty) make
    two-sided quoting mandatory just to score, carry sharper adverse-selection
    and gap risk, and leave little room between the quote and the boundary. So
    the rating is haircut as the price departs 0.50, symmetrically (0.05 and
    0.95 are equally extreme). The curve is shaped by ``PRICE_EXTREME_POW``:
    quadratic by default, so it's gentle near the centre (0.45 ≈ 0.55 ≈ full
    credit) and steep at the edges. Penalty ≤ 0 disables it (returns 1.0).
    """
    pen = config.PRICE_EXTREME_PENALTY
    if pen <= 0:
        return 1.0
    dist = min(abs(price - 0.5) * 2.0, 1.0)  # 0 at 0.50, 1 at 0.0/1.0
    return 1.0 - pen * dist ** max(config.PRICE_EXTREME_POW, 1.0)


def book_spread_quality(book_spread: float | None) -> float:
    """0..1 multiplier that sinks markets with a grossly dislocated orderbook.

    A healthy LP market has a tight live spread (a few cents, near the reward
    zone). A book whose two sides sit tens of cents apart is dislocated — most
    often an effectively-resolved outcome still left open (the losing side's
    bids collapse toward 0 while stale asks remain), or a market too illiquid to
    quote safely. In both cases the 'midpoint' is meaningless and resolution-gap
    / adverse-selection risk is severe, so the rating is haircut hard: full
    credit while the spread ≤ ``BOOK_SPREAD_OK_CENTS``, ramping down to
    ``BOOK_SPREAD_MAX_PENALTY`` by ``BOOK_SPREAD_BAD_CENTS``.

    Only applies to a MEASURED two-sided book. A one-sided or unfetched book
    (``book_spread`` None) is left untouched — one-sidedness is handled
    separately (book_state) and isn't itself penalised.
    """
    if book_spread is None:
        return 1.0
    cents = book_spread * 100.0
    lo = config.BOOK_SPREAD_OK_CENTS
    hi = max(config.BOOK_SPREAD_BAD_CENTS, lo + 1e-6)
    floor = config.BOOK_SPREAD_MAX_PENALTY
    if cents <= lo:
        return 1.0
    if cents >= hi:
        return floor
    frac = (cents - lo) / (hi - lo)
    return 1.0 - frac * (1.0 - floor)


def boundary_quality(best_bid: float | None, best_ask: float | None) -> float:
    """0..1 multiplier that sinks a ONE-SIDED book priced at the 0/1 boundary.

    Complements ``book_spread_quality`` (which only fires on a two-sided book).
    The residual trap: an effectively-resolved market whose live book is strictly
    one-sided with the resting side sitting at the edge — the book pricing the
    outcome as decided even while the snapshot price still lags:

    * **ask-only** with ``best_ask`` ≈ 1 → outcome ≈ certain (only sellers, at ~$1).
    * **bid-only** with ``best_bid`` ≈ 0 → outcome ≈ dead (only buyers, at ~$0).

    Graded by the resting side's distance to its boundary: full credit while ≥
    ``BOUNDARY_OK_CENTS``, ramping to ``BOUNDARY_MAX_PENALTY`` by
    ``BOUNDARY_BAD_CENTS``. A TWO-SIDED book (both prices present) returns 1.0 —
    it's left to ``book_spread_quality`` so a genuine tight longshot isn't
    double-penalised; an empty/unfetched book (both None) also returns 1.0.
    """
    if best_bid is not None and best_ask is not None:
        return 1.0  # two-sided → handled by book_spread_quality
    if best_ask is not None and best_bid is None:  # ask-only
        dist = 1.0 - best_ask  # distance to the top edge
    elif best_bid is not None and best_ask is None:  # bid-only
        dist = best_bid  # distance to the bottom edge
    else:
        return 1.0  # empty / unfetched
    cents = max(dist, 0.0) * 100.0
    lo = config.BOUNDARY_OK_CENTS
    bad = config.BOUNDARY_BAD_CENTS
    floor = config.BOUNDARY_MAX_PENALTY
    if cents >= lo:
        return 1.0
    if cents <= bad:
        return floor
    frac = (cents - bad) / max(lo - bad, 1e-6)
    return floor + frac * (1.0 - floor)


def volume_quality(
    volume_24hr: float | None, created_at: float = 0.0, *, now: float | None = None
) -> float:
    """0..1 multiplier that distrusts the rating on markets that barely trade.

    A market with little/no 24h volume has no real price discovery: its snapshot
    price and thin book are unreliable, so the competition/price/book signals the
    rating rests on are noise. Rather than let an OLD, still-untraded market post
    a fake S, haircut it until it has some volume: floor ``VOLUME_MIN_PENALTY``
    at $0 traded, ramping linearly to full credit by ``VOLUME_FULL_USD``.

    But zero volume on a BRAND-NEW market means nothing — it hasn't had time to
    trade yet, and a freshly-listed market with zero competition and an active
    pool is exactly what the detector should surface, not sink. So a market
    younger than ``VOLUME_GRACE_HOURS`` (known via ``created_at``) is exempt from
    this guard entirely, regardless of its volume. Unknown age (``created_at``
    0/unset) gets no grace and falls through to the normal volume-based haircut.

    Unknown volume (None — e.g. the rewards overlay is unavailable, so we simply
    don't have the figure) is left untouched (returns 1.0), so the guard is a
    safe no-op until real volume data flows in. ``VOLUME_FULL_USD`` ≤ 0 disables.
    """
    if created_at > 0 and config.VOLUME_GRACE_HOURS > 0:
        t = now if now is not None else time.time()
        age_hours = (t - created_at) / 3600.0
        if age_hours < config.VOLUME_GRACE_HOURS:
            return 1.0  # too new to judge — grace period
    if volume_24hr is None:
        return 1.0
    full = config.VOLUME_FULL_USD
    if full <= 0:
        return 1.0
    floor = config.VOLUME_MIN_PENALTY
    frac = min(max(volume_24hr, 0.0) / full, 1.0)
    return floor + frac * (1.0 - floor)


def size_priority_quality(min_size: float) -> float:
    """0..1 factor giving a DIRECT, monotonically decreasing preference for a
    lower ``min_size`` (fewer shares required to qualify for the reward zone).

    ``efficiency`` and ``access`` already discount a larger min_size through
    the capital proxy, but only via a saturating term — over the real range of
    min_size values (20 to 1000+ shares) that barely separates small sizes
    (20 vs 50 vs 100 differ by only a few points) and can be swamped by
    ``earning``/``share`` when a bigger min_size happens to sit on a bigger
    pool or a fixed absolute amount of competition (a bigger order captures a
    bigger slice of that fixed competition, so its ``share`` score rises with
    size — the opposite of what a "prefer fewer shares" rating should do).
    This factor is a plain function of ``min_size`` alone, immune to that
    interaction: 1.0 as size → 0, ~0.5 at ``SIZE_PRIORITY_K`` shares, and
    decaying smoothly (but never hitting a hard floor) as size grows further.
    """
    size = max(min_size, 1.0)
    k = config.SIZE_PRIORITY_K
    if k <= 0:
        return 1.0
    power = max(config.SIZE_PRIORITY_POW, 0.01)
    return 1.0 / (1.0 + (size / k) ** power)


def geo_risk_quality(question: str) -> float:
    """0..1 multiplier haircutting markets flagged as elevated geopolitical/
    military shock-risk (see ``config.GEO_RISK_PENALTY`` docstring).

    Flat, not graded: 1.0 normally, ``1.0 - GEO_RISK_PENALTY`` when the
    question text matches ``categories.GEO_RISK_KEYWORDS`` (a real-world event
    like a strike/invasion/blockade can gap the price any day regardless of
    how the book looks right now — a risk axis ``price_quality`` doesn't
    cover). ``GEO_RISK_PENALTY`` ≤ 0 disables it (returns 1.0).
    """
    pen = config.GEO_RISK_PENALTY
    if pen <= 0:
        return 1.0
    return 1.0 - pen if is_geo_risk(question) else 1.0


def build_sibling_counts(markets: list[Market]) -> dict[str, int]:
    """Group *markets* by ``neg_risk_market_id`` and count actively-scanned
    siblings per group (only markets with ``neg_risk`` true and a non-empty
    id are counted — plain binary markets never contribute or get looked up).

    Deliberately counts the in-memory scanned list, not the raw Gamma
    candidate count: it's free (no extra API calls, reuses this cycle's
    scan) and more precise (only reflects markets someone could actually be
    farming right now, not every dead/inactive candidate in the event).
    """
    counts: dict[str, int] = {}
    for m in markets:
        if not getattr(m, "neg_risk", False):
            continue
        gid = getattr(m, "neg_risk_market_id", "")
        if not gid:
            continue
        counts[gid] = counts.get(gid, 0) + 1
    return counts


def negrisk_structural_quality(sibling_count: int | None) -> float:
    """0..1 multiplier haircutting a neg-risk market with many actively-scanned
    siblings sharing its single reward pool (see ``config`` module docstring
    above ``NEGRISK_MULT_SMALL`` for the full rationale).

    ``sibling_count`` is None for a plain binary market (no ``neg_risk_market_id``
    to group by) — always full credit. Thresholds are on the sibling count
    INCLUDING the market itself, matching how many-way the actual pool split is.
    """
    if sibling_count is None or sibling_count < 4:
        return 1.0
    if sibling_count < 10:
        return config.NEGRISK_MULT_SMALL
    if sibling_count < 25:
        return config.NEGRISK_MULT_MEDIUM
    return config.NEGRISK_MULT_LARGE


def compute_rating(
    pool: float,
    est_daily: float,
    min_size: float,
    price: float,
    max_spread: float,
    competition: float | None,
    end_date: float = 0.0,
    book_spread: float | None = None,
    volume_24hr: float | None = None,
    created_at: float = 0.0,
    best_bid: float | None = None,
    best_ask: float | None = None,
    question: str = "",
    negrisk_sibling_count: int | None = None,
) -> float:
    """Composite 0–100 LP rating. Robust to unknown competition and end date.

    ``price`` drives a centrality factor (``price_quality``): markets near
    50/50 keep full credit, extreme-priced ones are haircut. It is deliberately
    NOT used in the capital estimate — two-sided quoting locks ~``min_size``
    dollars regardless of price (see ``capital`` below).

    ``book_spread`` (measured live top-of-book spread, price units) drives a
    dislocated-book guard (``book_spread_quality``) that crushes markets whose
    two sides are grossly far apart — the effectively-resolved / un-quotable
    trap. None (one-sided / unmeasured book) is left untouched.

    ``volume_24hr`` drives a zero-volume guard (``volume_quality``) that
    distrusts markets which have barely traded (unreliable price/book → fake
    ratings). None (unknown volume) is left untouched. ``created_at`` (market
    creation time) exempts a BRAND-NEW market from this guard — it hasn't had
    time to trade yet, unlike an old market nobody trades.

    ``best_bid`` / ``best_ask`` (live top of book) drive a boundary-collapse
    guard (``boundary_quality``) for the residual resolved-market trap that
    ``book_spread_quality`` misses: a strictly one-sided book priced at the 0/1
    edge. Two-sided / empty books are left untouched here.

    ``question`` drives a flat geopolitical/military shock-risk haircut
    (``geo_risk_quality``) — a different risk axis than ``price_quality``:
    a real-world event (strike/invasion/blockade...) can gap the price any
    day regardless of what the book looks like right now. Empty/unset
    question is left untouched (never flagged).

    ``negrisk_sibling_count`` (from ``build_sibling_counts``) drives a
    structural-competition haircut (``negrisk_structural_quality``) for a
    multi-outcome neg-risk market splitting one pool across many actively-
    scanned siblings. None (plain binary market) is left untouched.
    """
    size = max(min_size, 1.0)
    # Capital you must tie up, in dollars. LP rewards require quoting BOTH sides
    # near mid (mandatory at extreme prices), and a matched Yes+No pair always
    # costs $1 — so two-sided ``size``-share quoting locks up ~``size`` dollars
    # regardless of price. The old ``size*price`` proxy assumed one-sided entry
    # and badly under-counted capital on cheap longshots (price 0.05–0.20),
    # double-inflating both their efficiency and access scores.
    capital = max(size, 1.0)
    hw = _horizon_weight(end_date)

    efficiency = _sat(est_daily / capital, 0.04)  # daily ROI on capital
    # A huge ROI on pennies isn't a real opportunity — dampen efficiency when
    # the absolute dollars on offer are tiny.
    efficiency *= 0.40 + 0.60 * _sat(est_daily, 40.0)
    efficiency *= hw  # penalise near-expiry

    # Prize size — the *pool*, not your share of it. ``share`` below already
    # accounts for your realistic cut, so feeding share-adjusted est_daily here
    # (as before) double-counted competition: it hit earning AND share for the
    # same reason. Decoupled: pool → earning (prize), competition → share (cut).
    # k=300 keeps the old scale (old est_daily ≤ 0.5·pool saturated at 150).
    earning = _sat(pool, 300.0) * hw  # prize size, time-adjusted

    # Your realistic cut of the pool, sharing with other LPs (same model as
    # estimate_daily) — normalised onto 0..1 against the MAX_CAPTURE ceiling so
    # a near-zero orderbook snapshot no longer reads as "you own the pool".
    share = capture_share(competition, min_size) / max(config.MAX_CAPTURE, 1e-6)
    # Desired priority: Low (small positive) > None (=0) > Mild > Medium …
    # Mathematically, competition=0 yields the highest capture_share, but a
    # small positive confirms the market is active and someone is quoting there
    # (healthy signal). Apply a lift when competition is in the Low band.
    if competition is not None and 0 < competition <= config.COMP_LOW_X * max(min_size, 1.0):
        share = min(share * config.COMP_LOW_LIFT, 1.0)
    spread_room = min(max(max_spread, 0.0) / 5.0, 1.0)
    # Low capital barrier (friendly to small bankrolls), but gated by whether
    # real money is actually on offer — without the gate a $1/day micro-pool
    # earned ~8 free points just for a cheap entry. Now affordability only
    # scores when est_daily is non-trivial.
    access = (1.0 - min(capital / 500.0, 1.0)) * _sat(est_daily, 40.0)
    # Direct, monotonic preference for a lower min_size — see
    # size_priority_quality's docstring for why efficiency/access alone aren't
    # enough (they can be outweighed by earning/share when a bigger min_size
    # rides a bigger pool or a fixed absolute amount of competition). Also
    # horizon-weighted like efficiency/earning: a market closing in an hour
    # gives you no time to actually use a low capital requirement, so "easy to
    # enter" shouldn't prop up a near-expiry market's score either.
    size_priority = size_priority_quality(min_size) * hw
    score = (
        RATING_WEIGHTS["efficiency"] * efficiency
        + RATING_WEIGHTS["earning"] * earning
        + RATING_WEIGHTS["share"] * share
        + RATING_WEIGHTS["spread_room"] * spread_room
        + RATING_WEIGHTS["access"] * access
        + RATING_WEIGHTS["size_priority"] * size_priority
    )
    if competition is None:
        score *= config.RATING_UNKNOWN_PENALTY  # unmeasured → rank lower
    # $1/day minimum payout: a market that won't clear the floor pays $0 — crush
    # its score so it sinks regardless of an attractive-looking pool/spread.
    score *= payout_gate(est_daily)
    # Centred (≈50/50) markets are a better LP play than extreme-priced ones;
    # haircut the score as the price departs 0.50 (see price_quality).
    score *= price_quality(price)
    # Dislocated-book guard: crush markets whose live spread is grossly wide
    # (effectively-resolved / un-quotable traps) — see book_spread_quality.
    score *= book_spread_quality(book_spread)
    # Boundary-collapse guard: crush a one-sided book priced at the 0/1 edge —
    # the resolved-market trap that book_spread misses — see boundary_quality.
    score *= boundary_quality(best_bid, best_ask)
    # Zero-volume guard: distrust the rating on markets that have barely traded
    # (no real price discovery → the inputs are noise) — see volume_quality.
    # Brand-new markets (created_at) get a grace period — see volume_quality.
    score *= volume_quality(volume_24hr, created_at)
    # Geopolitical/military shock-risk guard: flat haircut on markets whose
    # question signals a real-world event that can gap the price any day —
    # see geo_risk_quality.
    score *= geo_risk_quality(question)
    # negRisk structural-competition guard: haircut a multi-outcome market
    # splitting one pool across many actively-scanned siblings — see
    # negrisk_structural_quality.
    score *= negrisk_structural_quality(negrisk_sibling_count)
    return round(100.0 * score, 1)


def rating_tier(score: float) -> tuple[str, str]:
    """Return (grade, emoji) for a rating score."""
    for threshold, grade, emoji in RATING_TIERS:
        if score >= threshold:
            return grade, emoji
    return "D", "⚪"
