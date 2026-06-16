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

    def test_is_valid(self):
        assert categories.is_valid("")          # all
        assert categories.is_valid("Sports")
        assert not categories.is_valid("Nope")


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
