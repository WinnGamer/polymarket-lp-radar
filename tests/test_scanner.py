"""Tests for scanner.py: filter, score, and caching logic."""
from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.config import Filters
from app.polymarket import Market
from app.scanner import (
    Opportunity,
    _cache_ts,
    coarse_pass,
    get_cached_markets,
    scan,
    scan_fresh,
    score,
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


# ---------------------------------------------------------------------------
# score
# ---------------------------------------------------------------------------

class TestScore:
    def test_no_competition_returns_pool(self):
        assert score(100.0, None) == 100.0

    def test_zero_competition_clamps_to_one(self):
        # max(0, 1) = 1, so score = pool / 1 * 1000
        assert score(50.0, 0.0) == pytest.approx(50000.0)

    def test_high_competition_lowers_score(self):
        assert score(100.0, 1000.0) < score(100.0, 10.0)

    def test_higher_pool_raises_score(self):
        assert score(200.0, 50.0) > score(100.0, 50.0)


# ---------------------------------------------------------------------------
# get_cached_markets / scan / scan_fresh
# ---------------------------------------------------------------------------

def _make_pm(markets=None, comp=None):
    pm = MagicMock()
    pm.fetch_reward_markets = AsyncMock(return_value=markets or [])
    pm.competition_in_zone = AsyncMock(return_value=comp)
    return pm


@pytest.mark.asyncio
async def test_scan_returns_empty_when_no_markets():
    import app.scanner as sc
    sc._cached_markets = []
    sc._cache_competition = {}
    sc._cache_ts = time.monotonic()  # mark fresh
    result = await scan(_make_pm(), Filters())
    assert result == []


@pytest.mark.asyncio
async def test_scan_fresh_forces_refresh():
    import app.scanner as sc
    m = make_market(pool=100.0, price=0.5)
    pm = _make_pm(markets=[m], comp=10.0)

    sc._cache_ts = 0.0  # stale
    result = await scan_fresh(pm, Filters())
    pm.fetch_reward_markets.assert_called_once()
    assert len(result) == 1
    assert result[0].pool == 100.0


@pytest.mark.asyncio
async def test_scan_uses_cache_when_fresh():
    import app.scanner as sc
    m = make_market(pool=77.0, price=0.5)
    sc._cached_markets = [m]
    sc._cache_competition = {"tok_yes": 5.0}
    sc._cache_ts = time.monotonic()  # mark fresh so no refresh

    pm = _make_pm()
    result = await scan(pm, Filters())
    pm.fetch_reward_markets.assert_not_called()
    assert len(result) == 1
    assert result[0].pool == 77.0


@pytest.mark.asyncio
async def test_scan_filters_by_max_competition():
    import app.scanner as sc
    m = make_market(pool=50.0, price=0.5, token_id_yes="tok")
    sc._cached_markets = [m]
    sc._cache_competition = {"tok": 999.0}
    sc._cache_ts = time.monotonic()

    f = Filters(max_competition=100.0)
    result = await scan(_make_pm(), f)
    assert result == []  # filtered out by competition
