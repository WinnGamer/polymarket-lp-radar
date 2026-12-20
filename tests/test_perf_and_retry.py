"""Tests for parallel book fetches and HTTP retry."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx

from app import config
from app.polymarket import Market, Polymarket
from app.scanner.cache import _gather_competition


# ---------------------------------------------------------------------------
# Parallel competition gathering
# ---------------------------------------------------------------------------

def _mk(token):
    return Market(condition_id="c", question="q", slug="s", pool=10.0,
                  max_spread=3.0, min_size=100.0, price=0.5, token_id_yes=token)


class TestGatherCompetition:
    def test_maps_each_token_to_its_competition(self):
        # Books come from one batched get_books call; competition is then
        # measured per market from the pre-fetched book.
        pm = MagicMock()
        pm.get_books = AsyncMock(return_value={"a": {}, "b": {}, "c": {}})
        pm.competition_in_zone = AsyncMock(side_effect=[1.0, 2.0, None])
        pm.zone_score = AsyncMock(side_effect=[1.0, 2.0, None])
        markets = [_mk("a"), _mk("b"), _mk("c")]
        out = asyncio.run(_gather_competition(pm, markets))
        assert out == {"a": 1.0, "b": 2.0, "c": None}


class TestGetBooks:
    def test_respects_concurrency_limit(self):
        # The concurrency bound now lives in get_books: chunked POST /books
        # requests run bounded by BOOK_CONCURRENCY.
        active = 0
        peak = 0

        class _Resp:
            status_code = 200

            def json(self):
                return []

        async def slow(_url, _body):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return _Resp()

        pm = Polymarket()
        pm._post = AsyncMock(side_effect=slow)
        tokens = [str(i) for i in range(20)]
        with patch.object(config, "BOOK_CONCURRENCY", 4), \
                patch.object(config, "BOOKS_BATCH_SIZE", 1):
            asyncio.run(pm.get_books(tokens))
        assert peak <= 4

    def test_maps_asset_id_to_book_and_misses_are_none(self):
        class _Resp:
            status_code = 200

            def json(self):
                return [{"asset_id": "a", "bids": [], "asks": []}]

        async def fake_post(_url, _body):
            return _Resp()

        pm = Polymarket()
        pm._post = AsyncMock(side_effect=fake_post)
        out = asyncio.run(pm.get_books(["a", "b"]))
        assert out["a"] == {"asset_id": "a", "bids": [], "asks": []}
        assert out["b"] is None  # not returned by the API → n/a downstream


# ---------------------------------------------------------------------------
# HTTP retry/backoff
# ---------------------------------------------------------------------------

class TestRetry:
    def test_retries_then_succeeds(self):
        pm = Polymarket()
        ok = httpx.Response(200, json={"ok": True}, request=httpx.Request("GET", "http://x"))
        err = httpx.Response(503, request=httpx.Request("GET", "http://x"))
        pm._client.get = AsyncMock(side_effect=[err, ok])
        with patch("asyncio.sleep", new=AsyncMock()):
            r = asyncio.run(pm._get("http://x"))
        assert r.status_code == 200
        assert pm._client.get.await_count == 2

    def test_returns_last_response_when_exhausted(self):
        pm = Polymarket()
        err = httpx.Response(500, request=httpx.Request("GET", "http://x"))
        pm._client.get = AsyncMock(return_value=err)
        with patch("asyncio.sleep", new=AsyncMock()):
            r = asyncio.run(pm._get("http://x", attempts=3))
        assert r.status_code == 500
        assert pm._client.get.await_count == 3

    def test_does_not_retry_on_404(self):
        pm = Polymarket()
        nf = httpx.Response(404, request=httpx.Request("GET", "http://x"))
        pm._client.get = AsyncMock(return_value=nf)
        with patch("asyncio.sleep", new=AsyncMock()):
            r = asyncio.run(pm._get("http://x"))
        assert r.status_code == 404
        assert pm._client.get.await_count == 1

    def test_records_429_and_uses_retry_after(self):
        pm = Polymarket()
        limited = httpx.Response(
            429,
            headers={"Retry-After": "0"},
            request=httpx.Request("GET", "http://x"),
        )
        ok = httpx.Response(200, request=httpx.Request("GET", "http://x"))
        pm._client.get = AsyncMock(side_effect=[limited, ok])
        with patch("asyncio.sleep", new=AsyncMock()) as sleep:
            r = asyncio.run(pm._get("http://x"))
        assert r.status_code == 200
        sleep.assert_awaited_once_with(0.0)
        assert pm.request_metrics()["responses_429"] == 1
