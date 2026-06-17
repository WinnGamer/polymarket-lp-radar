"""Tests for the scan_log rating-instrumentation table in db.py."""
from __future__ import annotations

import time

import pytest

from app import config, db


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "test.db"))
    yield


def _row(ts, cid, rating=50.0, comp=10.0, htc=24.0):
    # (ts, condition_id, rating, pool, competition, est_daily,
    #  price, min_size, max_spread, hours_to_close)
    return (ts, cid, rating, 100.0, comp, 20.0, 0.5, 250.0, 2.0, htc)


class TestScanLog:
    @pytest.mark.asyncio
    async def test_log_and_read_back(self, tmp_db):
        await db.init()
        now = int(time.time())
        await db.log_scan([_row(now, "c1"), _row(now, "c2", comp=None, htc=None)])
        got = await db.recent_scan_log(limit=10)
        assert len(got) == 2
        cids = {r[1] for r in got}
        assert cids == {"c1", "c2"}
        # NULLs round-trip as None (unknown competition / close time)
        c2 = next(r for r in got if r[1] == "c2")
        assert c2[4] is None and c2[9] is None

    @pytest.mark.asyncio
    async def test_empty_log_is_noop(self, tmp_db):
        await db.init()
        await db.log_scan([])
        assert await db.recent_scan_log() == []

    @pytest.mark.asyncio
    async def test_purge_removes_only_old_rows(self, tmp_db):
        await db.init()
        old = int(time.time()) - 40 * 86400
        new = int(time.time())
        await db.log_scan([_row(old, "old"), _row(new, "new")])
        removed = await db.purge_scan_log(30)
        assert removed == 1
        got = await db.recent_scan_log()
        assert len(got) == 1 and got[0][1] == "new"


class TestAlertJobBlockedUser:
    @pytest.mark.asyncio
    async def test_forbidden_autopauses_user(self, tmp_db, monkeypatch):
        """If a user blocked the bot, alert_job auto-pauses their alerts instead
        of throwing a Forbidden traceback every cycle."""
        import types
        from telegram.error import Forbidden
        from app import bot
        from app.scanner import Opportunity

        await db.init()
        chat_id = 555
        await db.upsert_user(chat_id)  # default filters -> enabled
        assert chat_id in await db.enabled_users()

        opp = Opportunity(condition_id="c1", question="Q?", slug="s", pool=100.0,
                          max_spread=2.0, min_size=100.0, price=0.5,
                          competition=10.0, est_daily=10.0, rating=70.0)

        async def fake_scan(pm, f, **kw):
            return [opp]

        async def fake_enrich(pm, opps):
            return None

        monkeypatch.setattr(bot, "scan", fake_scan)
        monkeypatch.setattr(bot, "enrich_events", fake_enrich)

        class FakeBot:
            async def send_message(self, *a, **k):
                raise Forbidden("Forbidden: bot was blocked by the user")

        ctx = types.SimpleNamespace(
            application=types.SimpleNamespace(bot_data={"pm": object()}),
            bot=FakeBot())

        await bot.alert_job(ctx)  # must NOT raise

        f = await db.get_filters(chat_id)
        assert f.enabled is False
        assert chat_id not in await db.enabled_users()
