"""Scan + filter + score logic for the LP opportunity detector."""
from __future__ import annotations

import asyncio
import math
import time
from dataclasses import asdict, dataclass

from . import config
from .categories import is_geo_risk
from .config import Filters
from .polymarket import (Market, Polymarket, apply_rewards_overlay,
                         book_spread, book_state, book_best)
from .shared_cache import shared_cache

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
    dist = min(abs(price - 0.5) * 2.0, 1.0)        # 0 at 0.50, 1 at 0.0/1.0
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
    if best_ask is not None and best_bid is None:      # ask-only
        dist = 1.0 - best_ask                          # distance to the top edge
    elif best_bid is not None and best_ask is None:    # bid-only
        dist = best_bid                                # distance to the bottom edge
    else:
        return 1.0                                     # empty / unfetched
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


def volume_quality(volume_24hr: float | None, created_at: float = 0.0,
                   *, now: float | None = None) -> float:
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


def compute_rating(pool: float, est_daily: float, min_size: float,
                   price: float, max_spread: float,
                   competition: float | None,
                   end_date: float = 0.0,
                   book_spread: float | None = None,
                   volume_24hr: float | None = None,
                   created_at: float = 0.0,
                   best_bid: float | None = None,
                   best_ask: float | None = None,
                   question: str = "",
                   negrisk_sibling_count: int | None = None) -> float:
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

    efficiency = _sat(est_daily / capital, 0.04)       # daily ROI on capital
    # A huge ROI on pennies isn't a real opportunity — dampen efficiency when
    # the absolute dollars on offer are tiny.
    efficiency *= 0.40 + 0.60 * _sat(est_daily, 40.0)
    efficiency *= hw                                   # penalise near-expiry

    # Prize size — the *pool*, not your share of it. ``share`` below already
    # accounts for your realistic cut, so feeding share-adjusted est_daily here
    # (as before) double-counted competition: it hit earning AND share for the
    # same reason. Decoupled: pool → earning (prize), competition → share (cut).
    # k=300 keeps the old scale (old est_daily ≤ 0.5·pool saturated at 150).
    earning = _sat(pool, 300.0) * hw                   # prize size, time-adjusted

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
        score *= config.RATING_UNKNOWN_PENALTY         # unmeasured → rank lower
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
    category: str = ""   # canonical top-level category
    event_title: str = ""  # parent event title (for the /rewards deep-link)
    event_slug: str = ""   # parent event slug (for a clean /event link)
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


def effective_competition(competition: float | None, min_size: float) -> float:
    """Realistic competing liquidity to use when splitting a reward pool.

    The daily reward pool is shared among *all* qualifying liquidity, never
    just you. The orderbook snapshot frequently reads ~0 resting size in the
    zone (thin book / momentary snapshot), which previously made the model
    hand you the *entire* pool — wildly optimistic. So we always add a baseline
    of ``ASSUMED_COMPETITORS`` minimum-size makers on top of whatever we
    measured.

    A *measured* empty book (competition == 0, the "None" cards) sits between:
    genuinely low competition, but an empty/wide book is suspicious (possibly a
    near-dead market, or competitors will flood in once a reward appears). So it
    gets a baseline ABOVE a healthy "Low" book (``ASSUMED_COMPETITORS``) — we
    don't hand you the whole pool — but BELOW a book we never fetched
    (``ASSUMED_COMPETITORS_UNKNOWN``), since here we DID look and saw nothing.
    This is what orders the levels Low > None > Mild in the rating.

    Unknown competition (book not fetched, the "n/a" cards) is treated MOST
    cautiously: not having looked is not evidence of low competition. It flows
    through estimate_daily into efficiency, earning and share, so n/a markets
    rank below otherwise-identical markets we actually measured.
    """
    size = max(min_size, 1.0)
    if competition is None:
        return size * config.ASSUMED_COMPETITORS_UNKNOWN
    if competition <= 0:
        return size * config.ASSUMED_COMPETITORS_ZERO
    return competition + size * config.ASSUMED_COMPETITORS


def capture_share(competition: float | None, min_size: float) -> float:
    """Fraction of the reward pool you'd realistically capture (0..MAX_CAPTURE)."""
    size = max(min_size, 1.0)
    share = size / (size + effective_competition(competition, min_size))
    return min(share, config.MAX_CAPTURE)


def estimate_daily(pool: float, competition: float | None, min_size: float) -> float:
    """Estimated $/day you'd earn placing the minimum qualifying size.

    LP rewards are split pro-rata among qualifying liquidity, so your realistic
    cut of the daily pool is ``pool * capture_share(...)`` — bounded by
    ``MAX_CAPTURE`` of the pool. This is a real dollar figure and will never
    equal the whole pool (which is the prize shared across *all* LPs).
    ``min_size`` of 0 is treated as 1 share to avoid div-by-zero.
    """
    return pool * capture_share(competition, min_size)


# ---------------------------------------------------------------------------
# Detector cache — shared inside one process.  Metadata and books have
# independent TTLs: the former is a large, slow sweep; the latter is the live
# component of the displayed price, spread and competition.
# ---------------------------------------------------------------------------

_cached_markets: list[Market] = []
_cache_competition: dict[str, float | None] = {}  # token_id -> competition
_cache_ts: float = 0.0  # market metadata fetch time (monotonic)
_book_cache_ts: float = 0.0
_cache_lock: asyncio.Lock | None = None

# Overlay cache (pool / volume / competitiveness) — refreshed on its OWN slow TTL
# (OVERLAY_TTL_SEC), separate from the fast market cache, because the sorted
# /multi fetch is expensive (~2.8s/page). Most market refreshes reuse this.
_cached_overlay: dict[str, dict] = {}
_cache_overlay_ts: float = 0.0


async def _get_overlay(pm: Polymarket) -> dict[str, dict]:
    """Return the rewards overlay, re-fetching only when older than the TTL.

    Keeps the last good overlay if a refresh yields nothing, so a transient
    empty/slow fetch never wipes the pool/volume enrichment.
    """
    global _cached_overlay, _cache_overlay_ts
    stale = time.monotonic() - _cache_overlay_ts > config.OVERLAY_TTL_SEC
    if not _cached_overlay:
        saved = await shared_cache().get("rewards-overlay")
        if saved and isinstance(saved.get("value"), dict):
            fetched_at = float(saved.get("fetched_at") or 0)
            age = max(0.0, time.time() - fetched_at)
            if age <= config.OVERLAY_TTL_SEC:
                _cached_overlay = saved["value"]
                _cache_overlay_ts = time.monotonic() - age
                stale = False
    if stale or not _cached_overlay:
        ov = await pm.fetch_rewards_overlay()
        if ov:
            _cached_overlay = ov
            _cache_overlay_ts = time.monotonic()
            await shared_cache().set(
                "rewards-overlay", {"fetched_at": time.time(), "value": ov},
                config.OVERLAY_TTL_SEC)
        elif stale:
            # nothing came back but we tried — avoid hammering until next TTL
            _cache_overlay_ts = time.monotonic()
    return _cached_overlay

# Pre-rated opportunity list — built once per cache generation, shared across
# all users in the same alert tick. See scan_rated() / filter_opportunities().
_rated_opps: list["Opportunity"] = []
_rated_opps_gen: tuple[float, float] | None = None


def _cache_generation() -> tuple[float, float]:
    """Version of the two cache components used to build rated opportunities."""
    return _cache_ts, _book_cache_ts


def cache_ages() -> dict[str, float | None]:
    """Return detector cache ages for persisted research snapshots.

    This is observability only.  In particular, it is not exposed to the paid
    quoter and cannot make an order-placement decision from cached data.
    """
    now = time.monotonic()
    return {
        "market": None if _cache_ts <= 0 else max(0.0, now - _cache_ts),
        "book": None if _book_cache_ts <= 0 else max(0.0, now - _book_cache_ts),
    }


def _get_lock() -> asyncio.Lock:
    global _cache_lock
    if _cache_lock is None:
        _cache_lock = asyncio.Lock()
    return _cache_lock


async def _refresh_books(pm: Polymarket) -> None:
    """Refresh only the bounded live-book pass for cached market metadata."""
    global _cache_competition, _book_cache_ts, _rated_opps_gen

    # Do not let a previously measured book masquerade as current after its
    # 30-second TTL.  scan() can still measure extra filtered candidates in the
    # same generation, but all old competition values are discarded first.
    _cache_competition = await _gather_competition(
        pm, _cached_markets[: config.MAX_BOOKS_PER_SCAN])
    _book_cache_ts = time.monotonic()
    _rated_opps_gen = None


async def _refresh_cache(pm: Polymarket) -> None:
    """Fetch all reward markets, then take a fresh bounded orderbook pass.

    Results are stored in module-level cache so multiple users in the same
    alert cycle share a single API sweep rather than each triggering one.
    """
    global _cached_markets, _cache_ts, _rated_opps_gen

    markets = await pm.fetch_reward_markets()

    # Overlay the richer /rewards/markets data (total pool incl. sponsors,
    # Polymarket's own competitiveness score, remaining budget) onto each
    # market. Best-effort: an empty overlay leaves native-pool behaviour intact.
    overlay = await _get_overlay(pm)  # slow, so cached on its own TTL
    if overlay:
        for m in markets:
            rec = overlay.get(m.condition_id)
            if rec:
                apply_rewards_overlay(m, rec)

    # Sort by the effective (total) pool descending so the (bounded) book pass
    # hits the most promising markets first — sponsored markets included.
    markets.sort(key=lambda m: m.effective_pool, reverse=True)

    _cached_markets = markets
    _cache_ts = time.monotonic()
    _rated_opps_gen = None
    # Persist only public metadata.  Book/fill/order state stays out of Redis;
    # each process always takes its own fresh book pass before display/rating.
    await shared_cache().set(
        "markets", {"fetched_at": time.time(),
                    "markets": [asdict(m) for m in _cached_markets]},
        config.MARKET_CACHE_TTL_SEC)
    await _refresh_books(pm)


async def _restore_shared_markets() -> bool:
    """Warm public market metadata from Redis after a process restart."""
    global _cached_markets, _cache_ts
    saved = await shared_cache().get("markets")
    if not saved or not isinstance(saved.get("markets"), list):
        return False
    try:
        age = max(0.0, time.time() - float(saved.get("fetched_at") or 0))
        if age > config.MARKET_CACHE_TTL_SEC:
            return False
        markets = [Market(**item) for item in saved["markets"] if isinstance(item, dict)]
    except (TypeError, ValueError):
        return False
    if not markets:
        return False
    # Dynamic orderbook fields could have been serialized just before a restart;
    # clear them so they cannot be mistaken for fresh before _refresh_books().
    for m in markets:
        m.book_spread = m.book_state = m.best_bid = m.best_ask = None
    _cached_markets = markets
    _cache_ts = time.monotonic() - age
    return True


async def _gather_competition(
    pm: Polymarket, markets: list[Market]
) -> dict[str, float | None]:
    """Compute competition for many markets from a single batched book fetch.

    All orderbooks are pulled in one (chunked) ``POST /books`` call, then the
    in-zone resting size is measured locally per market — turning dozens of
    single ``GET /book`` round-trips into one request. This is the main network
    win for the scan/alert loop.
    """
    books = await pm.get_books([m.token_id_yes for m in markets])
    out: dict[str, float | None] = {}
    for m in markets:
        book = books.get(m.token_id_yes)
        # Distance-weighted (quadratic, matches Polymarket's real scoring
        # rule) rather than a flat share sum — see Polymarket.zone_score.
        # Drives display_competition, the rating's share/capture math, AND
        # est_daily (the "~$/day you" card figure), so all three now reason
        # about the same realistic "how much this actually competes" number.
        out[m.token_id_yes] = await pm.zone_score(m, book=book)
        # Capture the live top-of-book spread + sidedness + best prices from the
        # same fetch (best prices feed the boundary-collapse guard).
        m.book_spread = book_spread(book)
        m.book_state = book_state(book)
        m.best_bid, m.best_ask = book_best(book)
        # `/sampling-markets` token prices can lag the live orderbook by a
        # material amount during fast markets.  The same book already fetched
        # for competition is authoritative for the displayed/rated price too.
        # Keep the snapshot fallback only for one-sided/empty books, where a
        # live midpoint cannot be formed.
        if m.best_bid is not None and m.best_ask is not None:
            m.price = (m.best_bid + m.best_ask) / 2.0
    return out


async def get_cached_markets(
    pm: Polymarket, max_age: float | None = None
) -> tuple[list[Market], dict[str, float | None]]:
    """Return cached markets with metadata and live-book TTLs enforced.

    ``max_age`` is an optional stricter book age for an interactive scan.  It
    never causes an unnecessary full metadata sweep; a cold metadata cache
    always fetches, of course.
    """
    book_max_age = config.BOOK_CACHE_TTL_SEC
    if max_age is not None:
        book_max_age = min(book_max_age, max_age)
    lock = _get_lock()
    async with lock:
        if not _cached_markets:
            await _restore_shared_markets()
        now = time.monotonic()
        if not _cached_markets or now - _cache_ts > config.MARKET_CACHE_TTL_SEC:
            await _refresh_cache(pm)
        elif now - _book_cache_ts > book_max_age:
            await _refresh_books(pm)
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
    todo: list[Market] = []
    for m in sorted(candidates, key=lambda x: x.effective_pool, reverse=True):
        if len(todo) >= limit:
            break
        if m.token_id_yes in comp_map:
            continue
        todo.append(m)
    if todo:
        comp_map.update(await _gather_competition(pm, todo))


def _build_opportunity(m: Market, comp_map: dict[str, float | None],
                        sibling_counts: dict[str, int] | None = None) -> Opportunity:
    comp = comp_map.get(m.token_id_yes)
    pool = m.effective_pool
    est = estimate_daily(pool, comp, m.min_size)
    sib = (sibling_counts or {}).get(m.neg_risk_market_id) if m.neg_risk and m.neg_risk_market_id else None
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
        rating=compute_rating(pool, est, m.min_size, m.price, m.max_spread,
                              comp, m.end_date, m.book_spread, m.volume_24hr,
                              m.created_at, m.best_bid, m.best_ask, m.question,
                              sib),
        category=m.category,
        end_date=m.end_date,
        api_competition=m.api_competition,
        remaining_reward=m.remaining_reward,
        book_spread=m.book_spread,
        book_state=m.book_state,
        volume_24hr=m.volume_24hr,
        created_at=m.created_at,
    )


async def scan_rated(pm: Polymarket) -> list[Opportunity]:
    """Return a pre-rated Opportunity list for ALL reward markets.

    Built once per market-cache generation and cached at module level.
    The alert job calls this once per tick, then each user filters the
    result cheaply via filter_opportunities() — no per-user API calls.
    """
    global _rated_opps, _rated_opps_gen

    markets, comp_map = await get_cached_markets(pm)

    lock = _get_lock()
    async with lock:
        generation = _cache_generation()
        if _rated_opps_gen == generation and _rated_opps:
            return _rated_opps

        snap_generation = generation
        markets_snap = list(_cached_markets)
        # comp_map is mutated in place by _gather_competition; take reference.

    by_cond = {m.condition_id: m for m in markets_snap}
    sibling_counts = build_sibling_counts(markets_snap)
    opps = [_build_opportunity(m, comp_map, sibling_counts) for m in markets_snap]
    opps.sort(key=lambda o: o.rating, reverse=True)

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
            sib = sibling_counts.get(m.neg_risk_market_id) if m.neg_risk and m.neg_risk_market_id else None
            o.rating = compute_rating(m.effective_pool, o.est_daily, m.min_size,
                                      m.price, m.max_spread, comp, m.end_date,
                                      m.book_spread, m.volume_24hr, m.created_at,
                                      m.best_bid, m.best_ask, m.question, sib)
        opps.sort(key=lambda o: o.rating, reverse=True)

    async with lock:
        if _cache_generation() == snap_generation:  # no refresh happened
            _rated_opps = opps
            _rated_opps_gen = snap_generation

    return opps


# Competition crowdedness, least→most crowded. ``display_competition`` returns
# these labels; the index here is the ordinal the ``max_competition`` filter
# compares against. "n/a" (unmeasured) is deliberately absent — it's handled
# separately (excluded when the filter is on).
_COMP_CROWDEDNESS = {"None": 0, "Low": 1, "Mild": 2, "Medium": 3,
                     "High": 4, "Intense": 5}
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


async def scan(pm: Polymarket, f: Filters, *,
               max_age: float | None = None) -> list[Opportunity]:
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

    # Second pass: we book by POOL but display by RATING, so a high-rated
    # mid-pool market can still read n/a (and gets the cautious unknown-comp
    # baseline). Book the still-unmeasured ones among the top slice we actually
    # show, then re-rate + re-sort so no shown card is n/a on stale guesswork.
    head_unmeasured = [
        by_cond[o.condition_id]
        for o in opportunities[: config.MAX_BOOKS_PER_SCAN]
        if o.competition is None and o.condition_id in by_cond
    ]
    if head_unmeasured:
        comp_map.update(await _gather_competition(pm, head_unmeasured))
        for o in opportunities:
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
            sib = sibling_counts.get(m.neg_risk_market_id) if m.neg_risk and m.neg_risk_market_id else None
            o.rating = compute_rating(m.effective_pool, o.est_daily, m.min_size,
                                      m.price, m.max_spread, comp, m.end_date,
                                      m.book_spread, m.volume_24hr, m.created_at,
                                      m.best_bid, m.best_ask, m.question, sib)
        opportunities.sort(key=lambda o: o.rating, reverse=True)

    if f.min_expected_payout > 0:
        opportunities = [o for o in opportunities
                         if o.est_daily >= f.min_expected_payout]
    if f.min_rating > 0:
        opportunities = [o for o in opportunities if o.rating >= f.min_rating]
    # Competition ceiling runs LAST, after the two-pass book measurement, so the
    # markets we'd actually show have a real label (not the n/a baseline).
    if f.max_competition > 0:
        opportunities = [o for o in opportunities
                         if passes_competition(o, f.max_competition)]
    return opportunities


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


async def scan_fresh(pm: Polymarket, f: Filters) -> list[Opportunity]:
    """Like scan() but biased toward fresh data (used by the /scan button).

    Refreshes the live book unless it is younger than SCAN_FRESH_MIN_AGE_SEC.
    Market metadata keeps its separate 1-3 minute TTL, so rapid re-scans do
    not each force a full ~7k-market sweep.
    """
    return await scan(pm, f, max_age=config.SCAN_FRESH_MIN_AGE_SEC)
