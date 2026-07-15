"""Tests for polymarket.py: normalization logic."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest

from app.polymarket import (
    Market, Polymarket, _pool, _yes_token, apply_rewards_overlay, normalize,
)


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

    def test_neg_risk_market_id_parsed(self):
        m = normalize(self._raw(neg_risk=True, neg_risk_market_id="event-123"))
        assert m.neg_risk is True
        assert m.neg_risk_market_id == "event-123"

    def test_neg_risk_market_id_defaults_empty(self):
        m = normalize(self._raw())
        assert m.neg_risk is False
        assert m.neg_risk_market_id == ""


class TestEffectivePool:
    def _mkt(self, **kw):
        base = dict(condition_id="c", question="q", slug="s", pool=10.0,
                    max_spread=2.0, min_size=100.0, price=0.5, token_id_yes="t")
        base.update(kw)
        return Market(**base)

    def test_falls_back_to_native_pool(self):
        # No overlay → effective_pool == native pool (no behaviour change).
        assert self._mkt(pool=10.0).effective_pool == pytest.approx(10.0)

    def test_uses_total_when_present(self):
        assert self._mkt(pool=10.0, total_pool=250.0).effective_pool == pytest.approx(250.0)


class TestApplyRewardsOverlay:
    def _mkt(self):
        return Market(condition_id="c", question="q", slug="s", pool=10.0,
                      max_spread=2.0, min_size=100.0, price=0.5, token_id_yes="t")

    def test_total_daily_rate_sets_total_pool(self):
        m = self._mkt()
        apply_rewards_overlay(m, {"total_daily_rate": "300"})
        assert m.total_pool == pytest.approx(300.0)
        assert m.effective_pool == pytest.approx(300.0)

    def test_native_plus_sponsored_when_no_total(self):
        m = self._mkt()
        apply_rewards_overlay(m, {"native_daily_rate": "10", "sponsored_daily_rate": "90"})
        assert m.total_pool == pytest.approx(100.0)

    def test_competitiveness_and_remaining(self):
        m = self._mkt()
        apply_rewards_overlay(m, {"market_competitiveness": "0.42",
                                  "remaining_reward_amount": "1234.5"})
        assert m.api_competition == pytest.approx(0.42)
        assert m.remaining_reward == pytest.approx(1234.5)

    def test_partial_overlay_does_not_zero_good_data(self):
        # An overlay missing the pool fields must not wipe the native pool.
        m = self._mkt()
        apply_rewards_overlay(m, {"market_competitiveness": "0.1"})
        assert m.total_pool == 0.0  # untouched
        assert m.effective_pool == pytest.approx(10.0)  # still native

    def test_zero_total_is_ignored(self):
        m = self._mkt()
        apply_rewards_overlay(m, {"total_daily_rate": "0"})
        assert m.total_pool == 0.0
        assert m.effective_pool == pytest.approx(10.0)


def _event_resp():
    return httpx.Response(
        200,
        json=[{"events": [{"title": "Big Match", "slug": "big-match"}]}],
        request=httpx.Request("GET", "http://x"),
    )


class TestCompetitionInZone:
    def _mkt(self, price=0.50, max_spread=2.0, min_size=100.0):
        return Market(condition_id="c", question="q", slug="s", pool=10.0,
                      max_spread=max_spread, min_size=min_size, price=price,
                      token_id_yes="t")

    def test_centers_on_live_midpoint_not_snapshot_price(self):
        # snapshot price says 0.50, but the live book sits around 0.60.
        # mid = (0.59+0.61)/2 = 0.60, band 0.02 → window [0.58, 0.62]: both in.
        # Centred (wrongly) on 0.50 the window would be [0.48,0.52]: both out.
        book = {"bids": [{"price": "0.59", "size": "100"}],
                "asks": [{"price": "0.61", "size": "200"}]}
        pm = Polymarket()
        pm.get_book = AsyncMock(return_value=book)
        total = asyncio.run(pm.competition_in_zone(self._mkt(price=0.50)))
        assert total == 300.0  # both levels fall in the mid-centred window

    def test_levels_outside_zone_excluded(self):
        book = {"bids": [{"price": "0.40", "size": "999"}],   # far below mid
                "asks": [{"price": "0.605", "size": "70"}]}
        pm = Polymarket()
        pm.get_book = AsyncMock(return_value=book)
        # mid = (0.40+0.605)/2 = 0.5025, band 0.02 → window [0.4825, 0.5225]
        total = asyncio.run(pm.competition_in_zone(self._mkt(price=0.50)))
        assert total == 0.0  # neither level lands in the zone

    def test_falls_back_to_price_when_one_side_empty(self):
        book = {"bids": [], "asks": [{"price": "0.51", "size": "80"}]}
        pm = Polymarket()
        pm.get_book = AsyncMock(return_value=book)
        # no bids → centre on snapshot price 0.50, band 0.02 → 0.51 is in-zone
        total = asyncio.run(pm.competition_in_zone(self._mkt(price=0.50)))
        assert total == 80.0

    def test_no_book_returns_none(self):
        pm = Polymarket()
        pm.get_book = AsyncMock(return_value=None)
        assert asyncio.run(pm.competition_in_zone(self._mkt())) is None


class TestZoneScore:
    """zone_score weights each level by Polymarket's real quadratic scoring
    rule (distance from midpoint), unlike competition_in_zone's flat sum."""

    def _mkt(self, price=0.50, max_spread=4.0, min_size=100.0):
        return Market(condition_id="c", question="q", slug="s", pool=10.0,
                      max_spread=max_spread, min_size=min_size, price=price,
                      token_id_yes="t")

    def test_at_midpoint_scores_full_size(self):
        # Both levels sit exactly on the midpoint -> s=0 -> weight=1.0.
        book = {"bids": [{"price": "0.50", "size": "100"}],
                "asks": [{"price": "0.50", "size": "200"}]}
        pm = Polymarket()
        pm.get_book = AsyncMock(return_value=book)
        total = asyncio.run(pm.zone_score(self._mkt(price=0.50)))
        assert total == pytest.approx(300.0)

    def test_at_zone_edge_scores_near_zero(self):
        # max_spread=4c; midpoint=0.50 (single side, falls back to price);
        # level 4c away sits exactly on the zone boundary -> weight=0.
        book = {"bids": [], "asks": [{"price": "0.54", "size": "500"}]}
        pm = Polymarket()
        pm.get_book = AsyncMock(return_value=book)
        total = asyncio.run(pm.zone_score(self._mkt(price=0.50, max_spread=4.0)))
        assert total == pytest.approx(0.0)

    def test_scores_strictly_less_than_flat_sum_off_center(self):
        # A level halfway to the zone edge still counts fully toward the flat
        # sum (competition_in_zone) but only partially toward zone_score.
        book = {"bids": [], "asks": [{"price": "0.52", "size": "500"}]}
        pm = Polymarket()
        pm.get_book = AsyncMock(return_value=book)
        weighted = asyncio.run(pm.zone_score(self._mkt(price=0.50, max_spread=4.0)))
        flat = asyncio.run(pm.competition_in_zone(self._mkt(price=0.50, max_spread=4.0)))
        assert 0.0 < weighted < flat == 500.0

    def test_levels_outside_zone_excluded(self):
        book = {"bids": [{"price": "0.40", "size": "999"}],
                "asks": [{"price": "0.605", "size": "70"}]}
        pm = Polymarket()
        pm.get_book = AsyncMock(return_value=book)
        total = asyncio.run(pm.zone_score(self._mkt(price=0.50, max_spread=2.0)))
        assert total == 0.0

    def test_no_book_returns_none(self):
        pm = Polymarket()
        pm.get_book = AsyncMock(return_value=None)
        assert asyncio.run(pm.zone_score(self._mkt())) is None

    def test_fetches_book_when_not_prefetched(self):
        pm = Polymarket()
        pm.get_book = AsyncMock(
            return_value={"bids": [{"price": "0.50", "size": "50"}], "asks": []})
        total = asyncio.run(pm.zone_score(self._mkt(price=0.50)))
        assert total == pytest.approx(50.0)
        pm.get_book.assert_awaited_once()


class TestEventInfoCache:
    def test_second_lookup_uses_cache(self):
        pm = Polymarket()
        pm._client.get = AsyncMock(return_value=_event_resp())
        first = asyncio.run(pm.event_info("some-market"))
        second = asyncio.run(pm.event_info("some-market"))
        assert first == ("Big Match", "big-match")
        assert second == first
        pm._client.get.assert_awaited_once()  # cached on second call

    def test_expired_cache_refetches(self):
        pm = Polymarket(event_ttl=0.0)  # everything is immediately stale
        pm._client.get = AsyncMock(return_value=_event_resp())
        asyncio.run(pm.event_info("some-market"))
        asyncio.run(pm.event_info("some-market"))
        assert pm._client.get.await_count == 2

    def test_transient_failure_not_cached(self):
        pm = Polymarket()
        err = httpx.Response(500, request=httpx.Request("GET", "http://x"))
        # first call: persistent 5xx -> returns ("","") and must NOT cache;
        # second call: success -> should hit the network again and succeed
        pm._client.get = AsyncMock(side_effect=[err, err, err, _event_resp()])
        from unittest.mock import patch
        with patch("asyncio.sleep", new=AsyncMock()):
            first = asyncio.run(pm.event_info("m"))
            second = asyncio.run(pm.event_info("m"))
        assert first == ("", "")
        assert second == ("Big Match", "big-match")
