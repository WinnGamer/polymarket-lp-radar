"""Tests for the liveness heartbeat job."""
from __future__ import annotations

import asyncio
import time
from unittest.mock import MagicMock

from app import config
from app.telegram import jobs as bot


class TestHeartbeat:
    def test_writes_fresh_timestamp_when_configured(self, tmp_path, monkeypatch):
        p = tmp_path / "heartbeat"
        monkeypatch.setattr(config, "HEARTBEAT_FILE", str(p))
        asyncio.run(bot.heartbeat_job(MagicMock()))
        assert p.exists()
        # The file holds a recent epoch second.
        assert abs(int(p.read_text()) - int(time.time())) < 5

    def test_noop_when_unset(self, monkeypatch):
        monkeypatch.setattr(config, "HEARTBEAT_FILE", "")
        # Must not raise and must not create anything.
        asyncio.run(bot.heartbeat_job(MagicMock()))

    def test_bad_path_does_not_raise(self, monkeypatch):
        # An unwritable path is logged, not fatal — the bot keeps running.
        monkeypatch.setattr(config, "HEARTBEAT_FILE", "/nonexistent-dir/hb")
        asyncio.run(bot.heartbeat_job(MagicMock()))
