"""Tests for polymarket.py: normalization logic."""
from __future__ import annotations

import pytest

from app.polymarket import Market, _pool, _yes_token, normalize


class TestPool:
    def test_empty_rewards(self):
        assert _pool({}) == 0.0

    def test_sums_rates(self):
        rewards = {"rates": [{"rewards_daily_rate": "10"}, {"rewards_daily_rate": "5.5"}]}
        assert _pool(rewards) == pytest.approx(15.5)

    def test_skips_none_rate(self):
        rewards = {"rates": [{"rewards_daily_rate": None}, {"rewards_daily_rate": "7"}]}
        assert _pool(rewards) == pytest.approx(7.0)


class TestYesToken:
    def test_picks_yes_by_outcome(self):
        tokens = [
            {"outcome": "No", "token_id": "no_id"},
            {"outcome": "Yes", "token_id": "yes_id"},
        ]
        t = _yes_token(tokens)
        assert t["token_id"] == "yes_id"

    def test_case_insensitive(self):
        tokens = [{"outcome": "YES", "token_id": "yes_id"}]
        assert _yes_token(tokens)["token_id"] == "yes_id"

    def test_falls_back_to_first(self):
        tokens = [{"outcome": "Maybe", "token_id": "first"}]
        assert _yes_token(tokens)["token_id"] == "first"

    def test_empty_returns_none(self):
        assert _yes_token([]) is None


class TestNormalize:
    def _raw(self, **kwargs):
        base = {
            "condition_id": "0x123",
            "question": "Test market",
            "market_slug": "test-market",
            "accepting_orders": True,
            "closed": False,
            "rewards": {
                "rates": [{"rewards_daily_rate": "20"}],
                "max_spread": 3,
                "min_size": 50,
            },
            "tokens": [{"outcome": "Yes", "token_id": "tok_yes", "price": "0.6"}],
        }
        base.update(kwargs)
        return base

    def test_valid_raw_produces_market(self):
        m = normalize(self._raw())
        assert isinstance(m, Market)
        assert m.pool == pytest.approx(20.0)
        assert m.price == pytest.approx(0.6)

    def test_closed_market_returns_none(self):
        assert normalize(self._raw(closed=True)) is None

    def test_not_accepting_orders_returns_none(self):
        assert normalize(self._raw(accepting_orders=False)) is None

    def test_zero_pool_returns_none(self):
        raw = self._raw()
        raw["rewards"]["rates"] = []
        assert normalize(raw) is None
