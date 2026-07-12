"""Tests for market category classification and the category filter."""
from __future__ import annotations

from app import categories
from app.config import Filters
from app.scanner import coarse_pass
from tests.test_scanner import make_market


class TestCategorize:
    def test_sports(self):
        assert categories.categorize(["Sports", "Soccer", "FIFA"]) == "Sports"

    def test_esports_wins_over_sports(self):
        # priority order: a market tagged both should classify as Esports
        assert categories.categorize(["Sports", "Esports", "CS2"]) == "Esports"

    def test_crypto(self):
        assert categories.categorize(["Crypto", "Bitcoin"]) == "Crypto"

    def test_politics(self):
        assert categories.categorize(["Politics", "Midterms", "Trump"]) == "Politics"

    def test_finance(self):
        assert categories.categorize(["Fed", "Economy", "CPI"]) == "Finance"

    def test_short_keyword_needs_exact_match(self):
        # "ai" must not match inside "Ukraine" / "campaign"
        assert categories.categorize(["Ukraine", "campaign"]) != "Tech & AI"
        assert categories.categorize(["AI", "Big Tech"]) == "Tech & AI"

    def test_no_tags_is_other(self):
        assert categories.categorize(None) == "Other"
        assert categories.categorize([]) == "Other"


class TestGeoRisk:
    def test_owner_example_iran_blockade(self):
        # The exact market that prompted this guard (owner request, 2026-07-12).
        assert categories.is_geo_risk(
            "Will the US announce a blockade on Iran by July 31?")

    def test_various_conflict_keywords(self):
        assert categories.is_geo_risk("Will Russia invade Ukraine in 2026?")
        assert categories.is_geo_risk("Will there be a ceasefire by June?")
        assert categories.is_geo_risk("Will Israel launch an airstrike on Iran?")
        assert categories.is_geo_risk("Will a coup happen in country X?")
        assert categories.is_geo_risk("Will the US declare war on country Y?")

    def test_case_insensitive(self):
        assert categories.is_geo_risk("WILL THERE BE A MILITARY STRIKE?")

    def test_ordinary_market_not_flagged(self):
        assert not categories.is_geo_risk("Will the Lakers win the NBA title?")
        assert not categories.is_geo_risk("Will Bitcoin hit $150k by July?")

    def test_no_false_positive_on_substrings(self):
        # "war" must not fire inside "award"/"reward"/"warriors" etc — whole
        # word/phrase match only (see GEO_RISK_KEYWORDS docstring).
        assert not categories.is_geo_risk("Will X win an award this year?")
        assert not categories.is_geo_risk("Will the reward pool exceed $500?")
        assert not categories.is_geo_risk("Will the Golden State Warriors win?")

    def test_empty_or_none(self):
        assert not categories.is_geo_risk("")
        assert not categories.is_geo_risk(None)


class TestCategoryFilter:
    def test_no_category_filter_passes_all(self):
        f = Filters(min_lp_pool=0, max_spread=10, max_min_shares=99999,
                    min_price=0, max_price=1, category="")
        assert coarse_pass(make_market(category="Sports"), f)
        assert coarse_pass(make_market(category="Crypto"), f)

    def test_category_filter_keeps_only_match(self):
        f = Filters(min_lp_pool=0, max_spread=10, max_min_shares=99999,
                    min_price=0, max_price=1, category="Crypto")
        assert coarse_pass(make_market(category="Crypto"), f)
        assert not coarse_pass(make_market(category="Sports"), f)
