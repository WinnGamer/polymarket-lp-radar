"""Tests for scanner.py: filter, score, and caching logic."""
from __future__ import annotations

import time
from unittest.mock import AsyncMock, MagicMock

import pytest

from app import config
from app.config import Filters
from app.polymarket import Market
from app.scanner import (
    Opportunity,
    build_sibling_counts,
    coarse_pass,
    compute_rating,
    estimate_daily,
    geo_risk_quality,
    negrisk_structural_quality,
    payout_gate,
    scan,
    scan_fresh,
    volume_quality,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_market(**kwargs) -> Market:
    defaults = dict(
        condition_id="0xabc",
        question="Will X happen?",
        slug="will-x-happen",
        pool=50.0,
        max_spread=3.0,
        min_size=100.0,
        price=0.5,
        token_id_yes="tok_yes",
    )
    defaults.update(kwargs)
    return Market(**defaults)


def default_filters(**kwargs) -> Filters:
    f = Filters()
    for k, v in kwargs.items():
        setattr(f, k, v)
    return f


# ---------------------------------------------------------------------------
# coarse_pass
# ---------------------------------------------------------------------------

class TestCoarsePass:
    def test_passes_default_filters(self):
        m = make_market(pool=10, max_spread=3, min_size=100, price=0.5)
        assert coarse_pass(m, Filters()) is True

    def test_fails_low_pool(self):
        m = make_market(pool=0.5)
        assert coarse_pass(m, default_filters(min_lp_pool=1.0)) is False

    def test_fails_high_spread(self):
        m = make_market(max_spread=10.0)
        assert coarse_pass(m, default_filters(max_spread=5.0)) is False

    def test_fails_high_min_size(self):
        m = make_market(min_size=2000.0)
        assert coarse_pass(m, default_filters(max_min_shares=1000.0)) is False

    def test_fails_price_too_low(self):
        m = make_market(price=0.01)
        assert coarse_pass(m, default_filters(min_price=0.05)) is False

    def test_fails_price_too_high(self):
        m = make_market(price=0.99)
        assert coarse_pass(m, default_filters(max_price=0.95)) is False

    def test_passes_exact_boundary(self):
        m = make_market(pool=1.0, max_spread=5.0, min_size=1000.0, price=0.05)
        f = Filters(min_lp_pool=1.0, max_spread=5.0, max_min_shares=1000.0,
                    min_price=0.05, max_price=0.95)
        assert coarse_pass(m, f) is True

    def test_min_hours_to_close_drops_imminent(self):
        soon = make_market(end_date=time.time() + 2 * 3600)
        assert coarse_pass(soon, default_filters(min_hours_to_close=6)) is False
        # unknown end date is kept (don't hide on missing data)
        unknown = make_market(end_date=0)
        assert coarse_pass(unknown, default_filters(min_hours_to_close=6)) is True

    def test_term_band_filters(self):
        soon = make_market(end_date=time.time() + 2 * 3600)
        far = make_market(end_date=time.time() + 30 * 24 * 3600)
        assert coarse_pass(soon, default_filters(term="soon")) is True
        assert coarse_pass(soon, default_filters(term="long")) is False
        assert coarse_pass(far, default_filters(term="long")) is True
        # unknown end date only matches the open-ended group
        unknown = make_market(end_date=0)
        assert coarse_pass(unknown, default_filters(term="open")) is True
        assert coarse_pass(unknown, default_filters(term="short")) is False


class TestMatchesTerm:
    def test_partition_and_unknown(self):
        from app.scanner import matches_term
        now = time.time()
        assert matches_term("soon", now + 2 * 3600, now=now) is True
        assert matches_term("short", now + 48 * 3600, now=now) is True
        assert matches_term("medium", now + 10 * 24 * 3600, now=now) is True
        assert matches_term("long", now + 30 * 24 * 3600, now=now) is True
        assert matches_term("open", now + 90 * 24 * 3600, now=now) is True
        assert matches_term("open", 0, now=now) is True
        assert matches_term("soon", 0, now=now) is False
        assert matches_term("", now + 5 * 3600, now=now) is True  # no filter


# ---------------------------------------------------------------------------
# score
# ---------------------------------------------------------------------------

class TestEstimateDaily:
    def test_unknown_competition_is_not_full_pool(self):
        # You never earn the whole pool — it's split among all LPs.
        est = estimate_daily(100.0, None, 250.0)
        assert 0.0 < est < 100.0

    def test_zero_competition_is_not_full_pool(self):
        # comp=0 is a suspicious empty book, not "you capture everything": it
        # assumes ASSUMED_COMPETITORS_ZERO (5) hidden makers -> capture 1/6.
        est = estimate_daily(1140.0, 0.0, 250.0)
        assert est < 1140.0
        assert est == pytest.approx(1140.0 / 6.0)  # 250/(250+250*5) = 1/6

    def test_capped_at_max_capture(self):
        from app.config import MAX_CAPTURE
        # Even with zero competition and huge size, never exceed the cap.
        assert estimate_daily(1000.0, 0.0, 1_000_000.0) <= 1000.0 * MAX_CAPTURE + 1e-6

    def test_bounded_by_pool(self):
        assert estimate_daily(100.0, 5.0, 250.0) <= 100.0

    def test_high_competition_lowers_estimate(self):
        assert estimate_daily(100.0, 1000.0, 250.0) < estimate_daily(100.0, 10.0, 250.0)

    def test_higher_pool_raises_estimate(self):
        assert estimate_daily(200.0, 50.0, 250.0) > estimate_daily(100.0, 50.0, 250.0)

    def test_zero_min_size_no_crash(self):
        # min_size 0 is treated as 1 share, no div-by-zero. comp=0 -> capture
        # 1/(1+ASSUMED_COMPETITORS_ZERO) = 1/6.
        assert estimate_daily(100.0, 0.0, 0.0) == pytest.approx(100.0 / 6.0)

    def test_unknown_more_pessimistic_than_confirmed_empty(self):
        # n/a (None) assumes more competition than a confirmed-empty book (0),
        # so its estimated earnings are lower.
        na = estimate_daily(1000.0, None, 250.0)
        empty = estimate_daily(1000.0, 0.0, 250.0)
        assert na < empty


class TestRatingCompetitionOrder:
    """The rating must rank competition levels Low > None > Mild > Medium >
    High > Intense — an empty book (None) keeps its low-competition credit but
    sits just behind a confirmed-live Low, never above it."""

    def _rate(self, competition, pool=1000.0, size=100.0):
        import time
        end = time.time() + 240 * 3600
        est = estimate_daily(pool, competition, size)
        return compute_rating(pool, est, size, 0.5, 4.0, competition, end)

    def test_levels_ranked_in_requested_order(self):
        size = 100.0
        low = self._rate(2 * size)
        none = self._rate(0.0)
        mild = self._rate(10 * size)
        medium = self._rate(40 * size)
        high = self._rate(100 * size)
        intense = self._rate(300 * size)
        assert low > none > mild > medium > high > intense

    def test_order_holds_on_small_pool(self):
        size = 100.0
        assert (self._rate(2 * size, pool=100.0)
                > self._rate(0.0, pool=100.0)
                > self._rate(10 * size, pool=100.0))


class TestDisplayCompetition:
    def _opp(self, competition, min_size=100.0):
        return Opportunity(
            condition_id="x", question="q", slug="s", pool=1.0,
            max_spread=3.0, min_size=min_size, price=0.5,
            competition=competition, est_daily=1.0,
        )

    def test_unknown_shows_na(self):
        assert self._opp(None, min_size=100).display_competition == "n/a"

    def test_zero_competition_shows_none(self):
        assert self._opp(0).display_competition == "None"

    def test_competition_levels_by_min_size_multiple(self):
        # min_size=100; thresholds: Low<=300 (3×), Mild<=1500 (15×),
        #                           Medium<=5000 (50×), High<=15000 (150×), Intense>150×
        assert self._opp(100).display_competition == "Low"       # 1× ≤ 3×
        assert self._opp(300).display_competition == "Low"       # 3× boundary
        assert self._opp(301).display_competition == "Mild"      # just above Low
        assert self._opp(1500).display_competition == "Mild"     # 15× boundary
        assert self._opp(1501).display_competition == "Medium"   # just above Mild
        assert self._opp(5000).display_competition == "Medium"   # 50× boundary
        assert self._opp(5001).display_competition == "High"     # just above Medium
        assert self._opp(15000).display_competition == "High"    # 150× boundary
        assert self._opp(15001).display_competition == "Intense" # above High


class TestPayoutGate:
    """$1/day minimum-payout rule: below the floor a market pays $0."""

    def test_at_or_below_floor_is_zero(self):
        assert payout_gate(config.MIN_PAYOUT_PER_DAY) == 0.0
        assert payout_gate(0.65) == 0.0
        assert payout_gate(0.0) == 0.0

    def test_full_credit_above_ramp(self):
        assert payout_gate(config.MIN_PAYOUT_PER_DAY * config.PAYOUT_FULL_MULT) == 1.0
        assert payout_gate(1000.0) == 1.0

    def test_more_earnable_ranks_higher_in_ramp(self):
        # Within the ramp, a market that pays more gets a strictly higher gate.
        assert payout_gate(2.0) > payout_gate(1.2)

    def test_disabled_when_floor_zero(self, monkeypatch):
        monkeypatch.setattr(config, "MIN_PAYOUT_PER_DAY", 0.0)
        assert payout_gate(0.01) == 1.0

    def test_rating_crushed_below_floor(self):
        # A fat pool whose realistic est_daily is under $1 scores ~0 (pays $0),
        # ranking below a modest pool that clears the floor.
        worthless = compute_rating(pool=1190.0, est_daily=0.9, min_size=200.0,
                                   price=0.25, max_spread=4.0, competition=240_000.0)
        real = compute_rating(pool=70.0, est_daily=5.0, min_size=20.0,
                              price=0.3, max_spread=4.0, competition=50.0)
        assert worthless == 0.0
        assert real > worthless


class TestPriceCentrality:
    """Centred (≈50/50) markets are a better LP play than extreme-priced ones,
    so the rating must rank a coin-flip above an otherwise-identical longshot —
    symmetrically (a 0.05 longshot and a 0.95 near-certainty are equally bad)."""

    def test_coin_flip_keeps_full_credit(self):
        from app.scanner import price_quality
        assert price_quality(0.5) == 1.0

    def test_extremes_are_penalised(self):
        from app.scanner import price_quality
        assert price_quality(0.05) < price_quality(0.5)
        assert price_quality(0.95) < price_quality(0.5)

    def test_penalty_is_symmetric(self):
        from app.scanner import price_quality
        assert price_quality(0.1) == pytest.approx(price_quality(0.9))
        assert price_quality(0.2) == pytest.approx(price_quality(0.8))

    def test_monotonic_toward_centre(self):
        from app.scanner import price_quality
        # the closer to 0.50, the higher the factor
        assert (price_quality(0.05) < price_quality(0.2)
                < price_quality(0.35) < price_quality(0.5))

    def test_disabled_when_penalty_zero(self, monkeypatch):
        from app.scanner import price_quality
        monkeypatch.setattr(config, "PRICE_EXTREME_PENALTY", 0.0)
        assert price_quality(0.05) == 1.0

    def test_centre_outranks_longshot_all_else_equal(self):
        # Same pool, est, size, spread, competition, horizon — only price differs.
        end = time.time() + 14 * 86400
        flip = compute_rating(300, 150, 100, 0.5, 4, 50, end_date=end)
        longshot = compute_rating(300, 150, 100, 0.05, 4, 50, end_date=end)
        assert flip > longshot

    def test_centre_outranks_near_certainty(self):
        end = time.time() + 14 * 86400
        flip = compute_rating(300, 150, 100, 0.5, 4, 50, end_date=end)
        high = compute_rating(300, 150, 100, 0.95, 4, 50, end_date=end)
        assert flip > high


class TestGeoRiskQuality:
    """Flat haircut for markets whose question signals geopolitical/military
    shock risk (owner request, 2026-07-12 — the Iran-blockade example)."""

    def test_flagged_question_is_haircut(self, monkeypatch):
        monkeypatch.setattr(config, "GEO_RISK_PENALTY", 0.25)
        assert geo_risk_quality(
            "Will the US announce a blockade on Iran by July 31?") == 0.75

    def test_ordinary_question_is_untouched(self, monkeypatch):
        monkeypatch.setattr(config, "GEO_RISK_PENALTY", 0.25)
        assert geo_risk_quality("Will the Lakers win the NBA title?") == 1.0

    def test_disabled_when_penalty_zero(self, monkeypatch):
        monkeypatch.setattr(config, "GEO_RISK_PENALTY", 0.0)
        assert geo_risk_quality("Will there be a military strike on Iran?") == 1.0

    def test_compute_rating_sinks_flagged_market(self):
        # Same pool/est/size/spread/competition/price/horizon — only the
        # question differs (the owner's exact Iran-blockade example vs a
        # neutral question of otherwise-identical shape).
        end = time.time() + 19 * 86400
        risky = compute_rating(1002, 236, 200, 0.48, 4, 50, end_date=end,
                               question="Will the US announce a blockade on Iran by July 31?")
        neutral = compute_rating(1002, 236, 200, 0.48, 4, 50, end_date=end,
                                 question="Will it rain in NYC on July 31?")
        assert risky < neutral

    def test_default_empty_question_never_flagged(self):
        end = time.time() + 19 * 86400
        no_question = compute_rating(1002, 236, 200, 0.48, 4, 50, end_date=end)
        neutral = compute_rating(1002, 236, 200, 0.48, 4, 50, end_date=end,
                                 question="Will it rain in NYC on July 31?")
        assert no_question == neutral


class TestNegriskStructuralGuard:
    """Structural-competition haircut for a multi-outcome neg-risk market
    splitting one pool across many actively-scanned siblings (owner Task 9,
    2026-07-15 — replaces a rejected volume/age-based penalty that would also
    have hit legit new low-competition binary markets)."""

    def test_negrisk_structural_quality_thresholds(self):
        assert negrisk_structural_quality(None) == 1.0
        assert negrisk_structural_quality(0) == 1.0
        assert negrisk_structural_quality(3) == 1.0
        assert negrisk_structural_quality(4) == config.NEGRISK_MULT_SMALL
        assert negrisk_structural_quality(9) == config.NEGRISK_MULT_SMALL
        assert negrisk_structural_quality(10) == config.NEGRISK_MULT_MEDIUM
        assert negrisk_structural_quality(24) == config.NEGRISK_MULT_MEDIUM
        assert negrisk_structural_quality(25) == config.NEGRISK_MULT_LARGE
        assert negrisk_structural_quality(46) == config.NEGRISK_MULT_LARGE

    def test_build_sibling_counts_groups_by_group_id(self):
        markets = (
            [make_market(condition_id=f"c{i}", token_id_yes=f"t{i}",
                         neg_risk=True, neg_risk_market_id="event-A")
             for i in range(5)]
            + [make_market(condition_id="c5", token_id_yes="t5",
                            neg_risk=True, neg_risk_market_id="event-B")]
        )
        counts = build_sibling_counts(markets)
        assert counts == {"event-A": 5, "event-B": 1}

    def test_build_sibling_counts_ignores_binary_and_unset_id(self):
        markets = [
            make_market(condition_id="bin", neg_risk=False),
            make_market(condition_id="unset-id", neg_risk=True, neg_risk_market_id=""),
        ]
        assert build_sibling_counts(markets) == {}

    def test_compute_rating_sinks_large_negrisk_group(self):
        # Same everything except sibling count -- Gowdy-style 46-candidate
        # event vs an identical market with no siblings.
        base = dict(pool=1002, est_daily=236, min_size=200, price=0.48,
                    max_spread=4, competition=50)
        crowded = compute_rating(**base, negrisk_sibling_count=46)
        solo = compute_rating(**base, negrisk_sibling_count=None)
        assert crowded < solo
        assert crowded == round(solo * config.NEGRISK_MULT_LARGE, 1)

    def test_compute_rating_untouched_below_threshold(self):
        base = dict(pool=1002, est_daily=236, min_size=200, price=0.48,
                    max_spread=4, competition=50)
        few_siblings = compute_rating(**base, negrisk_sibling_count=3)
        solo = compute_rating(**base, negrisk_sibling_count=None)
        assert few_siblings == solo


class TestBookSpread:
    """book_spread = the live best_ask-best_bid, distinct from reward max_spread."""

    def test_none_when_missing_or_empty(self):
        from app.polymarket import book_spread
        assert book_spread(None) is None
        assert book_spread({}) is None

    def test_none_when_one_side_empty(self):
        from app.polymarket import book_spread
        one_side = {"bids": [{"price": "0.4", "size": "10"}], "asks": []}
        assert book_spread(one_side) is None

    def test_best_ask_minus_best_bid(self):
        from app.polymarket import book_spread
        book = {"bids": [{"price": "0.40", "size": "5"}, {"price": "0.38", "size": "9"}],
                "asks": [{"price": "0.45", "size": "5"}, {"price": "0.47", "size": "9"}]}
        assert book_spread(book) == pytest.approx(0.05)  # 0.45 - 0.40

    def test_crossed_book_clamped_to_zero(self):
        from app.polymarket import book_spread
        crossed = {"bids": [{"price": "0.50", "size": "5"}],
                   "asks": [{"price": "0.48", "size": "5"}]}
        assert book_spread(crossed) == 0.0


class TestBookState:
    """book_state classifies sidedness so a one-sided book can still be labelled."""

    def test_none_when_not_fetched(self):
        from app.polymarket import book_state
        assert book_state(None) is None

    def test_two_sided(self):
        from app.polymarket import book_state
        b = {"bids": [{"price": "0.4", "size": "5"}],
             "asks": [{"price": "0.6", "size": "5"}]}
        assert book_state(b) == "two_sided"

    def test_ask_only(self):
        from app.polymarket import book_state
        b = {"bids": [], "asks": [{"price": "0.97", "size": "28"}]}
        assert book_state(b) == "ask_only"

    def test_bid_only(self):
        from app.polymarket import book_state
        b = {"bids": [{"price": "0.03", "size": "28"}], "asks": []}
        assert book_state(b) == "bid_only"

    def test_empty(self):
        from app.polymarket import book_state
        assert book_state({"bids": [], "asks": []}) == "empty"


class TestMaxCompetitionFilter:
    """max_competition ordinal ceiling: 0=off, 1=None, 2=≤Low … 5=≤High. n/a
    (unmeasured) markets are excluded whenever the filter is on."""

    def _opp(self, competition, min_size=100.0):
        return Opportunity(
            condition_id="x", question="q", slug="s", pool=100.0,
            max_spread=3.0, min_size=min_size, price=0.5,
            competition=competition, est_daily=10.0)

    def test_off_passes_everything(self):
        from app.scanner import passes_competition
        assert passes_competition(self._opp(None), 0) is True
        assert passes_competition(self._opp(100_000), 0) is True

    def test_ceiling_low_allows_none_and_low_only(self):
        from app.scanner import passes_competition
        # min_size=100 → None=0, Low≤300, Mild≤1500, Intense>15000
        assert passes_competition(self._opp(0), 2) is True       # None
        assert passes_competition(self._opp(100), 2) is True     # Low
        assert passes_competition(self._opp(1000), 2) is False   # Mild
        assert passes_competition(self._opp(30_000), 2) is False # Intense

    def test_ceiling_none_only(self):
        from app.scanner import passes_competition
        assert passes_competition(self._opp(0), 1) is True       # None
        assert passes_competition(self._opp(100), 1) is False    # Low excluded

    def test_na_excluded_when_on_but_shown_when_off(self):
        from app.scanner import passes_competition
        assert passes_competition(self._opp(None), 2) is False   # n/a hidden
        assert passes_competition(self._opp(None), 0) is True    # off → shown

    def test_filter_opportunities_applies_ceiling(self):
        from app.scanner import filter_opportunities
        low = self._opp(100)       # Low
        crowded = self._opp(30_000)  # Intense
        na = self._opp(None)         # n/a
        out = filter_opportunities([low, crowded, na],
                                   default_filters(max_competition=2))
        assert low in out and crowded not in out and na not in out


class TestBookSpreadGuard:
    """A grossly wide live spread (dislocated / effectively-resolved book) must
    crush the rating — the REBORN-style trap where the outcome is decided but
    the market is still open with rewards."""

    def test_quality_full_credit_when_tight(self):
        from app.scanner import book_spread_quality
        assert book_spread_quality(0.03) == 1.0        # 3¢ — healthy
        assert book_spread_quality(None) == 1.0        # one-sided/unmeasured

    def test_quality_floor_when_grossly_wide(self):
        from app import config
        from app.scanner import book_spread_quality
        assert book_spread_quality(0.74) == config.BOOK_SPREAD_MAX_PENALTY  # 74¢

    def test_quality_ramps_between(self):
        from app.scanner import book_spread_quality
        mid = book_spread_quality(0.19)   # 19¢ — between ok(8) and bad(30)
        assert config.BOOK_SPREAD_MAX_PENALTY < mid < 1.0

    def test_wide_book_rates_far_below_tight_book(self):
        # Same market, only the live book spread differs.
        end = time.time() + 14 * 86400
        tight = compute_rating(419, 70, 50, 0.43, 4, 0.0, end_date=end,
                               book_spread=0.03)
        wide = compute_rating(419, 70, 50, 0.43, 4, 0.0, end_date=end,
                              book_spread=0.74)
        assert wide < tight
        # compute_rating rounds its return to 1 decimal, so allow a small
        # rounding slack instead of an exact-equality epsilon (the underlying
        # unrounded ratio is exactly BOOK_SPREAD_MAX_PENALTY).
        assert wide <= tight * config.BOOK_SPREAD_MAX_PENALTY + 0.1

    def test_none_book_spread_no_penalty(self):
        # A one-sided/unmeasured book must not be penalised by this guard.
        end = time.time() + 14 * 86400
        a = compute_rating(419, 70, 50, 0.43, 4, 0.0, end_date=end, book_spread=None)
        b = compute_rating(419, 70, 50, 0.43, 4, 0.0, end_date=end)  # default None
        assert a == b


class TestBoundaryGuard:
    """A strictly one-sided book priced at the 0/1 edge = the live book pricing
    the outcome as decided (the resolved-market trap book_spread_quality misses,
    since it only fires on two-sided books)."""

    def test_ask_only_at_top_boundary_penalised(self):
        from app.scanner import boundary_quality
        # ask-only, best_ask 0.995 → 0.5¢ from the top → floor penalty
        assert boundary_quality(None, 0.995) == config.BOUNDARY_MAX_PENALTY

    def test_bid_only_at_bottom_boundary_penalised(self):
        from app.scanner import boundary_quality
        # bid-only, best_bid 0.005 → 0.5¢ from the bottom → floor penalty
        assert boundary_quality(0.005, None) == config.BOUNDARY_MAX_PENALTY

    def test_one_sided_away_from_boundary_full_credit(self):
        from app.scanner import boundary_quality
        assert boundary_quality(None, 0.60) == 1.0   # ask-only mid → fine (thin, not resolved)
        assert boundary_quality(0.40, None) == 1.0   # bid-only mid → fine

    def test_two_sided_book_untouched(self):
        from app.scanner import boundary_quality
        # both sides present → left to book_spread_quality, even at the edge
        assert boundary_quality(0.001, 0.98) == 1.0

    def test_empty_or_unfetched_untouched(self):
        from app.scanner import boundary_quality
        assert boundary_quality(None, None) == 1.0

    def test_ramps_between(self):
        from app.scanner import boundary_quality
        mid = boundary_quality(None, 0.975)   # 2.5¢ from top, between bad(1) and ok(4)
        assert config.BOUNDARY_MAX_PENALTY < mid < 1.0

    def test_resolved_one_sided_market_sinks_in_rating(self):
        # End-to-end: a fat pool, moderate snapshot price (0.43), but the LIVE
        # book is ask-only at 0.99 → effectively resolved → must be crushed.
        end = time.time() + 14 * 86400
        trap = compute_rating(976, 160, 50, 0.43, 4, 0.0, end_date=end,
                              best_bid=None, best_ask=0.99)
        healthy = compute_rating(976, 160, 50, 0.43, 4, 0.0, end_date=end,
                                 best_bid=0.42, best_ask=0.44)
        assert trap < healthy
        # Same rounding-slack rationale as the book-spread guard test above.
        assert trap <= healthy * config.BOUNDARY_MAX_PENALTY + 0.1


class TestVolumeGuard:
    """A barely-traded market has no real price discovery, so its rating inputs
    are noise — the guard sinks it until it has some 24h volume. Unknown volume
    is a safe no-op (e.g. rewards overlay unavailable)."""

    def test_unknown_volume_no_penalty(self):
        from app.scanner import volume_quality
        assert volume_quality(None) == 1.0

    def test_full_credit_above_threshold(self):
        from app.scanner import volume_quality
        assert volume_quality(config.VOLUME_FULL_USD) == 1.0
        assert volume_quality(1e9) == 1.0

    def test_floor_at_zero_volume(self):
        from app.scanner import volume_quality
        assert volume_quality(0.0) == config.VOLUME_MIN_PENALTY

    def test_ramps_between(self):
        from app.scanner import volume_quality
        mid = volume_quality(config.VOLUME_FULL_USD / 2.0)
        assert config.VOLUME_MIN_PENALTY < mid < 1.0

    def test_zero_volume_rates_below_traded(self):
        end = time.time() + 14 * 86400
        fresh = compute_rating(500, 80, 50, 0.5, 4, 50, end_date=end, volume_24hr=0.0)
        traded = compute_rating(500, 80, 50, 0.5, 4, 50, end_date=end, volume_24hr=5000.0)
        assert fresh < traded

    def test_unknown_volume_matches_no_arg(self):
        end = time.time() + 14 * 86400
        a = compute_rating(500, 80, 50, 0.5, 4, 50, end_date=end, volume_24hr=None)
        b = compute_rating(500, 80, 50, 0.5, 4, 50, end_date=end)  # default None
        assert a == b

    def test_overlay_parses_volume(self):
        from app.polymarket import Market, apply_rewards_overlay
        m = Market(condition_id="c", question="q", slug="s", pool=10.0,
                   max_spread=3.0, min_size=50.0, price=0.5, token_id_yes="t")
        apply_rewards_overlay(m, {"volume_24hr": "4200.5"})
        assert m.volume_24hr == 4200.5

    @pytest.mark.asyncio
    async def test_overlay_merges_current_pool_with_multi_volume(self):
        # /current gives the pool; the low-volume /multi pass adds competitiveness
        # + volume. The two must merge onto the same condition_id (verified live
        # shapes 2026-07-07). /multi is fetched via _fetch_low_volume_overlay.
        from app.polymarket import Polymarket
        pm = Polymarket()

        async def fake_current(path, deadline=None):
            return {"c1": {"condition_id": "c1", "total_daily_rate": 100,
                           "native_daily_rate": 100}}

        async def fake_low_vol(deadline=None):
            return {"c1": {"condition_id": "c1", "market_competitiveness": 5,
                           "volume_24hr": 4200},
                    "c2": {"condition_id": "c2", "volume_24hr": 0}}

        pm._fetch_overlay_source = fake_current
        pm._fetch_low_volume_overlay = fake_low_vol
        ov = await pm.fetch_rewards_overlay()
        await pm.aclose()
        assert ov["c1"]["total_daily_rate"] == 100        # pool kept from /current
        assert ov["c1"]["market_competitiveness"] == 5    # enriched from /multi
        assert ov["c1"]["volume_24hr"] == 4200
        assert ov["c2"]["volume_24hr"] == 0               # multi-only market kept

    @pytest.mark.asyncio
    async def test_low_volume_overlay_stops_at_threshold(self, monkeypatch):
        # /multi is fetched volume-ascending; once a page clears VOLUME_FULL_USD
        # we stop (later markets are all above the threshold → guard gives full
        # credit regardless), so we never paginate the whole huge list.
        import types

        from app import config
        from app.polymarket import Polymarket
        monkeypatch.setattr(config, "VOLUME_FULL_USD", 1000.0)
        monkeypatch.setattr(config, "OVERLAY_MULTI_MAX_PAGES", 10)
        pm = Polymarket()
        pages = [
            {"data": [{"condition_id": "a", "volume_24hr": 0},
                      {"condition_id": "b", "volume_24hr": 50}], "next_cursor": "p1"},
            {"data": [{"condition_id": "c", "volume_24hr": 900},
                      {"condition_id": "d", "volume_24hr": 1500}], "next_cursor": "p2"},
            {"data": [{"condition_id": "e", "volume_24hr": 9000}], "next_cursor": ""},
        ]
        calls = {"n": 0}

        async def fake_get(url, params=None, attempts=3):
            i = calls["n"]
            calls["n"] += 1
            return types.SimpleNamespace(status_code=200, json=lambda: pages[i])

        pm._get = fake_get
        out = await pm._fetch_low_volume_overlay()
        await pm.aclose()
        assert calls["n"] == 2                     # stopped after the page that cleared $1000
        assert set(out) == {"a", "b", "c", "d"}    # page-3 (all high-vol) never fetched
        assert "e" not in out


class TestVolumeGraceForNewMarkets:
    """Zero volume on a BRAND-NEW market means nothing — it hasn't had time to
    trade yet. This is the opposite of the zero-volume trap: a freshly-listed
    market with zero competition is exactly what the detector should surface,
    so it must be exempt from the volume guard during a grace period."""

    def test_young_market_zero_volume_gets_full_credit(self):
        now = time.time()
        created = now - 3600  # 1 hour old
        assert volume_quality(0.0, created, now=now) == 1.0

    def test_old_market_zero_volume_still_penalised(self):
        now = time.time()
        created = now - 30 * 86400  # 30 days old
        assert volume_quality(0.0, created, now=now) == config.VOLUME_MIN_PENALTY

    def test_grace_expires_at_threshold(self):
        now = time.time()
        just_inside = now - (config.VOLUME_GRACE_HOURS - 1) * 3600
        just_outside = now - (config.VOLUME_GRACE_HOURS + 1) * 3600
        assert volume_quality(0.0, just_inside, now=now) == 1.0
        assert volume_quality(0.0, just_outside, now=now) == config.VOLUME_MIN_PENALTY

    def test_unknown_created_at_gets_no_grace(self):
        # created_at=0 (unknown) must NOT be treated as "brand new" — it falls
        # through to the normal volume-based haircut like before this feature.
        now = time.time()
        assert volume_quality(0.0, 0.0, now=now) == config.VOLUME_MIN_PENALTY

    def test_grace_disabled_when_zero(self, monkeypatch):
        monkeypatch.setattr(config, "VOLUME_GRACE_HOURS", 0.0)
        now = time.time()
        created = now - 3600
        assert volume_quality(0.0, created, now=now) == config.VOLUME_MIN_PENALTY

    def test_young_market_rating_not_crushed(self):
        # End-to-end: a 1-hour-old market with zero volume must rate the same
        # as one with plenty of volume — the guard shouldn't touch it at all.
        end = time.time() + 14 * 86400
        now = time.time()
        created = now - 3600
        young_zero_vol = compute_rating(500, 80, 50, 0.5, 4, 50, end_date=end,
                                        volume_24hr=0.0, created_at=created)
        traded = compute_rating(500, 80, 50, 0.5, 4, 50, end_date=end,
                                volume_24hr=5000.0, created_at=created)
        assert young_zero_vol == traded

    def test_overlay_parses_created_at(self):
        from app.polymarket import Market, apply_rewards_overlay
        m = Market(condition_id="c", question="q", slug="s", pool=10.0,
                   max_spread=3.0, min_size=50.0, price=0.5, token_id_yes="t")
        apply_rewards_overlay(m, {"created_at": "2026-07-07T12:00:00Z"})
        assert m.created_at > 0


class TestDisplaySpread:
    def _opp(self, max_spread):
        return Opportunity(
            condition_id="x", question="q", slug="s", pool=1.0,
            max_spread=max_spread, min_size=1.0, price=0.5,
            competition=None, est_daily=1.0,
        )

    def test_floors_half_step(self):
        # API 2.5 -> UI shows ±2¢
        assert self._opp(2.5).display_spread == 2

    def test_floors_other_values(self):
        assert self._opp(3.5).display_spread == 3
        assert self._opp(5.5).display_spread == 5
        assert self._opp(0.2).display_spread == 0


# ---------------------------------------------------------------------------
# get_cached_markets / scan / scan_fresh
# ---------------------------------------------------------------------------

def _make_pm(markets=None, comp=None):
    pm = MagicMock()
    pm.fetch_reward_markets = AsyncMock(return_value=markets or [])
    pm.fetch_rewards_overlay = AsyncMock(return_value={})
    pm.get_books = AsyncMock(return_value={})
    pm.competition_in_zone = AsyncMock(return_value=comp)
    pm.zone_score = AsyncMock(return_value=comp)
    return pm


@pytest.mark.asyncio
async def test_overlay_cache_reuses_within_ttl(monkeypatch):
    # The overlay is slow (sorted /multi ~2.8s/page), so it's cached on its own
    # TTL and reused across the frequent market refreshes instead of re-fetched.
    import app.scanner.cache as sc
    sc._cached_overlay = {}
    sc._cache_overlay_ts = 0.0
    monkeypatch.setattr(config, "OVERLAY_TTL_SEC", 900)
    calls = {"n": 0}

    async def fake_overlay():
        calls["n"] += 1
        return {"c1": {"total_daily_rate": 5}}

    pm = MagicMock()
    pm.fetch_rewards_overlay = fake_overlay
    o1 = await sc._get_overlay(pm)
    o2 = await sc._get_overlay(pm)                 # within TTL → no re-fetch
    assert calls["n"] == 1 and o1 == o2 == {"c1": {"total_daily_rate": 5}}
    sc._cache_overlay_ts -= 1000                   # force stale
    await sc._get_overlay(pm)
    assert calls["n"] == 2
    sc._cached_overlay = {}                         # don't leak into other tests
    sc._cache_overlay_ts = 0.0


@pytest.mark.asyncio
async def test_scan_returns_empty_when_no_markets():
    import app.scanner.cache as sc
    sc._cached_markets = []
    sc._cache_competition = {}
    sc._cache_ts = time.monotonic()  # mark fresh
    result = await scan(_make_pm(), Filters())
    assert result == []


@pytest.mark.asyncio
async def test_scan_fresh_forces_refresh():
    import app.scanner.cache as sc
    m = make_market(pool=100.0, price=0.5)
    pm = _make_pm(markets=[m], comp=10.0)

    sc._cache_ts = 0.0  # stale
    result = await scan_fresh(pm, Filters())
    pm.fetch_reward_markets.assert_called_once()
    assert len(result) == 1
    assert result[0].pool == 100.0


@pytest.mark.asyncio
async def test_book_pass_replaces_stale_snapshot_price_with_live_midpoint():
    """The rating/display price must follow the two-sided live book."""
    import app.scanner.cache as sc

    market = make_market(price=0.595, token_id_yes="tok_yes")
    book = {
        "bids": [{"price": "0.92", "size": "20"}],
        "asks": [{"price": "0.99", "size": "20"}],
    }
    pm = _make_pm(comp=0.0)
    pm.get_books = AsyncMock(return_value={"tok_yes": book})

    await sc._gather_competition(pm, [market])

    assert market.price == pytest.approx(0.955)
    assert market.best_bid == pytest.approx(0.92)
    assert market.best_ask == pytest.approx(0.99)


@pytest.mark.asyncio
async def test_book_pass_keeps_snapshot_price_for_one_sided_book():
    import app.scanner.cache as sc

    market = make_market(price=0.41, token_id_yes="tok_yes")
    book = {"bids": [{"price": "0.40", "size": "20"}], "asks": []}
    pm = _make_pm(comp=0.0)
    pm.get_books = AsyncMock(return_value={"tok_yes": book})

    await sc._gather_competition(pm, [market])

    assert market.price == pytest.approx(0.41)


@pytest.mark.asyncio
async def test_scan_fresh_reuses_recent_cache():
    # A manual re-scan within SCAN_FRESH_MIN_AGE_SEC must NOT trigger a full
    # market re-fetch — it reuses the warm cache.
    import app.scanner.cache as sc
    m = make_market(pool=88.0, price=0.5)
    sc._cached_markets = [m]
    sc._cache_competition = {"tok_yes": 5.0}
    sc._cache_ts = time.monotonic()  # just refreshed

    pm = _make_pm()
    result = await scan_fresh(pm, Filters())
    pm.fetch_reward_markets.assert_not_called()
    assert len(result) == 1
    assert result[0].pool == 88.0


@pytest.mark.asyncio
async def test_stale_book_refresh_does_not_repeat_market_sweep(monkeypatch):
    """Books age out in seconds; the full rewards-market list does not."""
    import app.scanner.cache as sc

    market = make_market(pool=88.0, price=0.5)
    sc._cached_markets = [market]
    sc._cache_competition = {market.token_id_yes: 5.0}
    sc._cache_ts = time.monotonic()  # market metadata remains fresh
    sc._book_cache_ts = 0.0          # but its live book is stale
    monkeypatch.setattr(config, "MARKET_CACHE_TTL_SEC", 120)
    monkeypatch.setattr(config, "BOOK_CACHE_TTL_SEC", 30)

    pm = _make_pm(comp=7.0)
    markets, comp = await sc.get_cached_markets(pm)

    pm.fetch_reward_markets.assert_not_called()
    pm.get_books.assert_awaited_once()
    assert markets == [market]
    assert comp[market.token_id_yes] == 7.0


@pytest.mark.asyncio
async def test_manual_scan_can_require_fresher_book_than_default_cache(monkeypatch):
    """A tap after 20s refreshes the book without the expensive metadata call."""
    import app.scanner.cache as sc

    market = make_market(pool=88.0, price=0.5)
    sc._cached_markets = [market]
    sc._cache_competition = {market.token_id_yes: 5.0}
    sc._cache_ts = time.monotonic()
    sc._book_cache_ts = time.monotonic() - 25.0
    monkeypatch.setattr(config, "MARKET_CACHE_TTL_SEC", 120)
    monkeypatch.setattr(config, "BOOK_CACHE_TTL_SEC", 30)

    pm = _make_pm(comp=7.0)
    await sc.get_cached_markets(pm, max_age=20)

    pm.fetch_reward_markets.assert_not_called()
    pm.get_books.assert_awaited_once()


@pytest.mark.asyncio
async def test_cold_process_restores_public_metadata_from_shared_cache(monkeypatch):
    """Restart recovery still takes a fresh book before using cached metadata."""
    from dataclasses import asdict

    import app.scanner.cache as sc

    market = make_market(pool=88.0, price=0.5)

    class FakeSharedCache:
        async def get(self, key):
            if key == "markets":
                return {"fetched_at": time.time(), "markets": [asdict(market)]}
            return None

        async def set(self, *args):
            return None

    sc._cached_markets = []
    sc._cache_competition = {}
    sc._cache_ts = 0.0
    sc._book_cache_ts = 0.0
    monkeypatch.setattr(sc, "shared_cache", lambda: FakeSharedCache())

    pm = _make_pm(comp=7.0)
    markets, comp = await sc.get_cached_markets(pm)

    pm.fetch_reward_markets.assert_not_called()
    pm.get_books.assert_awaited_once()
    assert markets[0].condition_id == market.condition_id
    assert comp[market.token_id_yes] == 7.0


@pytest.mark.asyncio
async def test_scan_books_displayed_market_not_just_top_pool(monkeypatch):
    """Regression: we book competition by POOL but display by RATING. A
    high-rated but mid-pool market must still get its book measured (not left
    n/a) — the second pass books the slice we actually show.

    Setup: a fat-pool market that closes in an hour (horizon ~0 → rating in the
    floor) outranks-by-pool a smaller far-dated market that rates higher. With
    the book cap at 1, the first (pool-ordered) pass only books the fat one; the
    far-dated market must be picked up by the rating-ordered second pass."""
    import app.scanner.cache as sc
    from app import config

    monkeypatch.setattr(config, "MAX_BOOKS_PER_SCAN", 1)
    now = time.time()
    fat_soon = make_market(condition_id="0xfat", token_id_yes="tok_fat",
                           pool=1000.0, price=0.5, end_date=now + 3600)
    lean_far = make_market(condition_id="0xlean", token_id_yes="tok_lean",
                           pool=200.0, price=0.5, end_date=now + 14 * 86400)
    sc._cached_markets = [fat_soon, lean_far]
    sc._cache_competition = {}
    sc._cache_ts = time.monotonic()  # fresh, no re-fetch

    pm = _make_pm(comp=7.0)
    result = await scan(pm, Filters())

    by_cond = {o.condition_id: o for o in result}
    # The lean-far market rates above the about-to-close fat one and is shown…
    assert result[0].condition_id == "0xlean"
    # …so its competition is measured, NOT left as n/a.
    assert by_cond["0xlean"].competition == 7.0


@pytest.mark.asyncio
async def test_scan_uses_cache_when_fresh():
    import app.scanner.cache as sc
    m = make_market(pool=77.0, price=0.5)
    sc._cached_markets = [m]
    sc._cache_competition = {"tok_yes": 5.0}
    sc._cache_ts = time.monotonic()  # mark fresh so no refresh

    pm = _make_pm()
    result = await scan(pm, Filters())
    pm.fetch_reward_markets.assert_not_called()
    assert len(result) == 1
    assert result[0].pool == 77.0


# ---------------------------------------------------------------------------
# LP Rating
# ---------------------------------------------------------------------------

from app.scanner.rating import _horizon_weight, rating_tier  # noqa: E402


class TestHorizonWeight:
    def test_unknown_end_date_is_neutral(self):
        assert _horizon_weight(0) == pytest.approx(0.85)

    def test_closing_in_one_hour_is_near_zero(self):
        soon = time.time() + 3600
        assert _horizon_weight(soon) < 0.15

    def test_closing_in_two_weeks_is_near_one(self):
        far = time.time() + 14 * 86400
        assert _horizon_weight(far) > 0.95

    def test_longer_horizon_scores_higher(self):
        now = time.time()
        short = _horizon_weight(now + 1 * 86400)
        long_ = _horizon_weight(now + 10 * 86400)
        assert long_ > short


class TestRating:
    def test_score_in_range(self):
        s = compute_rating(pool=300, est_daily=200, min_size=50,
                           price=0.4, max_spread=4, competition=100)
        assert 0.0 <= s <= 100.0

    def test_higher_efficiency_rates_higher(self):
        # same everything, but one needs far less capital for the same $/day
        cheap = compute_rating(300, 150, min_size=20, price=0.2,
                              max_spread=4, competition=50)
        pricey = compute_rating(300, 150, min_size=2000, price=0.9,
                               max_spread=4, competition=50)
        assert cheap > pricey

    def test_more_competition_rates_lower(self):
        low = compute_rating(300, 150, 100, 0.5, 4, competition=10)
        high = compute_rating(300, 150, 100, 0.5, 4, competition=5000)
        assert low > high

    def test_unknown_competition_is_discounted(self):
        # n/a (book not fetched) is weaker evidence than a measured book, so an
        # unmeasured market must rate strictly below an otherwise-identical
        # measured one — both via the higher assumed-competitors baseline and
        # the flat RATING_UNKNOWN_PENALTY haircut.
        known = compute_rating(300, 150, 100, 0.5, 4, competition=100)
        unknown = compute_rating(300, 150, 100, 0.5, 4, competition=None)
        assert unknown < known

    def test_unknown_competition_rates_below_confirmed_empty(self):
        # "not looked" should rank below a confirmed-empty book, never above it.
        empty = compute_rating(300, 150, 100, 0.5, 4, competition=0)
        unknown = compute_rating(300, 150, 100, 0.5, 4, competition=None)
        assert unknown < empty

    def test_near_expiry_rates_much_lower_than_long_running(self):
        far = time.time() + 14 * 86400
        near = time.time() + 1 * 3600
        r_far = compute_rating(300, 150, 100, 0.5, 4, 50, end_date=far)
        r_near = compute_rating(300, 150, 100, 0.5, 4, 50, end_date=near)
        assert r_far > r_near * 3  # at least 3× penalty for closing in 1h

    def test_trivial_pool_not_propped_up_by_access(self):
        # Cheap entry but a $1/day pool earns pennies — accessibility is now
        # gated by real earnings, so this stays D-tier instead of riding the
        # old flat ~8-point access boost up into C.
        s = compute_rating(pool=1, est_daily=0.5, min_size=20,
                           price=0.5, max_spread=4, competition=0)
        assert s < 25

    def test_big_pool_outranks_tiny_pool_same_share(self):
        # earning now tracks pool size (not your share), so a fat pool beats a
        # tiny one when competition/entry are equal.
        big = compute_rating(800, 200, 100, 0.5, 4, competition=50)
        tiny = compute_rating(8, 2, 100, 0.5, 4, competition=50)
        assert big > tiny

    def test_na_market_rates_below_confirmed_empty_market(self):
        # Same market, but one's competition is measured-empty and the other's
        # is unknown — the unknown one must rate lower (caution about no data).
        pool, ms = 1000.0, 250.0
        na = compute_rating(pool, estimate_daily(pool, None, ms), ms, 0.5, 4, None)
        empty = compute_rating(pool, estimate_daily(pool, 0.0, ms), ms, 0.5, 4, 0.0)
        assert na < empty

    def test_tiers_ordered(self):
        assert rating_tier(95)[0] == "S"
        assert rating_tier(70)[0] == "A"
        assert rating_tier(55)[0] == "B"
        assert rating_tier(40)[0] == "C"
        assert rating_tier(10)[0] == "D"


class TestSizePriority:
    """A lower min_size (fewer shares required) must rate strictly higher, all
    else equal — not just via the capital proxy in efficiency/access, which
    was too weak to guarantee this on its own (see scanner.size_priority_quality
    docstring)."""

    def _rate(self, size, pool=300.0, competition=None):
        end = time.time() + 14 * 86400
        est = estimate_daily(pool, competition, size)
        return compute_rating(pool, est, size, 0.5, 4, competition, end_date=end)

    def test_smaller_size_rates_higher_same_relative_competition(self):
        # competition scales with size (2x min_size each time) — a scenario
        # where est_daily is identical for every size.
        sizes = [10, 20, 50, 100, 250, 500, 1000]
        ratings = [self._rate(s, competition=2 * s) for s in sizes]
        assert ratings == sorted(ratings, reverse=True)
        assert ratings[0] > ratings[-1]

    def test_smaller_size_beats_much_bigger_size_fixed_absolute_competition(self):
        # A FIXED absolute amount of competing liquidity means a small size
        # faces much heavier RELATIVE crowding than a large one at the same
        # comp value (e.g. comp=100 is "Intense" for a 20-share market but
        # "Low" for a 1000-share one) — a genuinely worse opportunity, so
        # full monotonicity isn't expected here. But the two extremes, where
        # the small size still clears the $1/day payout floor, must keep
        # size 20 rated at least as high as a 50x-bigger size once earnings
        # aren't crushed by the floor.
        far_apart = self._rate(20, competition=100.0), self._rate(1000, competition=100.0)
        assert far_apart[0] >= far_apart[1]

    def test_smaller_size_rates_higher_confirmed_empty_book(self):
        sizes = [10, 20, 50, 100, 250, 500, 1000]
        ratings = [self._rate(s, competition=0.0) for s in sizes]
        assert ratings == sorted(ratings, reverse=True)

    def test_size_priority_quality_monotonic_and_bounded(self):
        from app.scanner import size_priority_quality
        sizes = [1, 10, 20, 50, 100, 250, 500, 1000, 5000]
        vals = [size_priority_quality(s) for s in sizes]
        assert vals == sorted(vals, reverse=True)
        assert all(0.0 < v <= 1.0 for v in vals)

    def test_size_priority_horizon_weighted(self):
        # A near-expiry market shouldn't get propped up by a low min_size —
        # size_priority is horizon-weighted like efficiency/earning.
        far = time.time() + 14 * 86400
        near = time.time() + 1 * 3600
        r_far = compute_rating(300, 150, 20, 0.5, 4, 50, end_date=far)
        r_near = compute_rating(300, 150, 20, 0.5, 4, 50, end_date=near)
        assert r_far > r_near * 3

    def test_opportunity_tier_properties(self):
        o = Opportunity(
            condition_id="c", question="q", slug="s", pool=300, max_spread=4,
            min_size=50, price=0.4, competition=100, est_daily=200, rating=85.0,
        )
        assert o.tier == "S" and o.tier_emoji == "🔥"
