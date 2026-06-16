"""Tests for admin access control, parallel book fetches, and HTTP retry."""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from app import bot, config
from app.polymarket import Market, Polymarket
from app.scanner import _gather_competition


# ---------------------------------------------------------------------------
# Access control
# ---------------------------------------------------------------------------

def _fake_update(chat_id, *, callback=False):
    upd = MagicMock()
    upd.effective_chat.id = chat_id
    if callback:
        upd.callback_query = AsyncMock()
        upd.effective_message = None
    else:
        upd.callback_query = None
        upd.effective_message = AsyncMock()
    return upd


class TestIsAdmin:
    def test_empty_allowlist_allows_everyone(self):
        with patch.object(config, "ADMIN_CHAT_IDS", frozenset()):
            assert bot._is_admin(123) is True
            assert bot._is_admin(None) is True

    def test_allowlist_permits_member(self):
        with patch.object(config, "ADMIN_CHAT_IDS", frozenset({111})):
            assert bot._is_admin(111) is True

    def test_allowlist_blocks_outsider(self):
        with patch.object(config, "ADMIN_CHAT_IDS", frozenset({111})):
            assert bot._is_admin(222) is False
            assert bot._is_admin(None) is False


class TestAdminOnlyDecorator:
    def test_blocks_non_admin_message(self):
        inner = AsyncMock()
        wrapped = bot.admin_only(inner)
        upd = _fake_update(999)
        with patch.object(config, "ADMIN_CHAT_IDS", frozenset({111})):
            asyncio.run(wrapped(upd, MagicMock()))
        inner.assert_not_called()
        upd.effective_message.reply_text.assert_awaited_once()

    def test_blocks_non_admin_callback_with_alert(self):
        inner = AsyncMock()
        wrapped = bot.admin_only(inner)
        upd = _fake_update(999, callback=True)
        with patch.object(config, "ADMIN_CHAT_IDS", frozenset({111})):
            asyncio.run(wrapped(upd, MagicMock()))
        inner.assert_not_called()
        upd.callback_query.answer.assert_awaited_once()

    def test_allows_admin(self):
        inner = AsyncMock()
        wrapped = bot.admin_only(inner)
        upd = _fake_update(111)
        with patch.object(config, "ADMIN_CHAT_IDS", frozenset({111})):
            asyncio.run(wrapped(upd, MagicMock()))
        inner.assert_awaited_once()


# ---------------------------------------------------------------------------
# Parallel competition gathering
# ---------------------------------------------------------------------------

def _mk(token):
    return Market(condition_id="c", question="q", slug="s", pool=10.0,
                  max_spread=3.0, min_size=100.0, price=0.5, token_id_yes=token)


class TestGatherCompetition:
    def test_maps_each_token_to_its_competition(self):
        pm = MagicMock()
        pm.competition_in_zone = AsyncMock(side_effect=[1.0, 2.0, None])
        markets = [_mk("a"), _mk("b"), _mk("c")]
        out = asyncio.run(_gather_competition(pm, markets))
        assert out == {"a": 1.0, "b": 2.0, "c": None}

    def test_respects_concurrency_limit(self):
        active = 0
        peak = 0

        async def slow(_m):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return 1.0

        pm = MagicMock()
        pm.competition_in_zone = AsyncMock(side_effect=slow)
        markets = [_mk(str(i)) for i in range(20)]
        with patch.object(config, "BOOK_CONCURRENCY", 4):
            asyncio.run(_gather_competition(pm, markets))
        assert peak <= 4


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
