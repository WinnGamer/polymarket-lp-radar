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
    # matches _SCAN_LOG_COLS: (ts, condition_id, rating, pool, competition,
    #  est_daily, price, min_size, max_spread, hours_to_close, api_competition,
    #  remaining_reward, volume_24hr, formula_version, book_spread,
    #  book_state, market_cache_age_sec, book_cache_age_sec)
    return (ts, cid, rating, 100.0, comp, 20.0, 0.5, 250.0, 2.0, htc, 0.3, 500.0,
            1500.0, "2026-07-07", 0.02, "two_sided", 12.0, 3.0)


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
        # Book state and the actual cache ages make the historical rows useful
        # for calibration: distinguish a real live-book observation from a
        # merely cached market-metadata snapshot.
        c1 = next(r for r in got if r[1] == "c1")
        assert c1[14:18] == (0.02, "two_sided", 12.0, 3.0)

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


class TestAlertDedup:
    @pytest.mark.asyncio
    async def test_new_markets_alert_then_marked_go_quiet(self, tmp_db):
        await db.init()
        items = [("a", 100.0), ("b", 200.0)]
        # Nothing recorded yet → both warrant a ping.
        assert await db.should_alert_many(1, items) == {"a", "b"}
        # Empty input is a no-op (no query, no rows).
        assert await db.should_alert_many(1, []) == set()
        # After marking, within cooldown and pool unchanged → silent.
        await db.mark_alerted_many(1, items)
        assert await db.should_alert_many(1, items) == set()

    @pytest.mark.asyncio
    async def test_pool_move_re_alerts(self, tmp_db, monkeypatch):
        await db.init()
        await db.mark_alerted_many(1, [("a", 100.0)])
        monkeypatch.setattr(config, "POOL_CHANGE_REALERT", 0.25)
        assert await db.should_alert_many(1, [("a", 130.0)]) == {"a"}   # +30%
        assert await db.should_alert_many(1, [("a", 110.0)]) == set()   # +10%

    @pytest.mark.asyncio
    async def test_cooldown_elapsed_re_alerts(self, tmp_db, monkeypatch):
        await db.init()
        await db.mark_alerted_many(1, [("a", 100.0)])
        monkeypatch.setattr(config, "ALERT_COOLDOWN_SEC", 0)  # already elapsed
        assert await db.should_alert_many(1, [("a", 100.0)]) == {"a"}

    @pytest.mark.asyncio
    async def test_dedup_is_per_user(self, tmp_db):
        await db.init()
        await db.mark_alerted_many(1, [("a", 100.0)])
        # User 2 never alerted on "a" → still alertable for them.
        assert await db.should_alert_many(2, [("a", 100.0)]) == {"a"}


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

        async def fake_scan_rated(pm):
            return [opp]

        async def fake_enrich(pm, opps):
            return None

        # alert_job rates once per tick via scan_rated, then filters per user
        # (filter_opportunities runs for real — the default filters pass this opp).
        monkeypatch.setattr(bot, "scan_rated", fake_scan_rated)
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


def _opp(cid="c1", pool=100.0, rating=70.0):
    from app.scanner import Opportunity
    return Opportunity(condition_id=cid, question="Q?", slug=cid, pool=pool,
                       max_spread=2.0, min_size=100.0, price=0.5,
                       competition=10.0, est_daily=10.0, rating=rating)


class _RecordingBot:
    def __init__(self):
        self.sent: list = []
        self.edited: list = []
        self.deleted: list = []
        self._next_id = 1000

    async def send_message(self, chat_id, body, **k):
        import types
        self._next_id += 1
        self.sent.append((chat_id, body))
        return types.SimpleNamespace(message_id=self._next_id)

    async def edit_message_text(self, body, chat_id=None, message_id=None, **k):
        self.edited.append((chat_id, message_id, body))

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))


class TestAlertInterval:
    @pytest.mark.asyncio
    async def test_interval_roundtrips(self, tmp_db):
        await db.init()
        await db.upsert_user(7)
        assert (await db.get_filters(7)).alert_interval_sec == 1800.0
        await db.set_filter(7, "alert_interval_sec", 300.0)
        assert (await db.get_filters(7)).alert_interval_sec == 300.0


class TestMaxCompetition:
    @pytest.mark.asyncio
    async def test_max_competition_roundtrips(self, tmp_db):
        await db.init()
        await db.upsert_user(9)
        assert (await db.get_filters(9)).max_competition == 0.0  # off by default
        await db.set_filter(9, "max_competition", 2.0)           # ≤ Low
        assert (await db.get_filters(9)).max_competition == 2.0


class TestAlertBoard:
    """The digest board: post once, refresh in place, re-post only on news."""

    def _ctx(self, bot_):
        import types
        return types.SimpleNamespace(
            application=types.SimpleNamespace(bot_data={"pm": object()}),
            bot=bot_)

    async def _setup(self, monkeypatch, opps_ref):
        from app import bot
        await db.init()
        chat_id = 42
        await db.upsert_user(chat_id)

        async def fake_scan_rated(pm):
            return list(opps_ref["opps"])

        async def fake_enrich(pm, opps):
            return None

        # alert_job rates once per tick via scan_rated, then filters per user
        # (filter_opportunities runs for real — default filters pass these opps).
        monkeypatch.setattr(bot, "scan_rated", fake_scan_rated)
        monkeypatch.setattr(bot, "enrich_events", fake_enrich)
        return bot, chat_id

    @pytest.mark.asyncio
    async def test_first_cycle_posts_then_quiet(self, tmp_db, monkeypatch):
        ref = {"opps": [_opp("c1", 100.0)]}
        bot, chat_id = await self._setup(monkeypatch, ref)
        rb = _RecordingBot()
        ctx = self._ctx(rb)

        await bot.alert_job(ctx)
        assert len(rb.sent) == 1           # new market -> board posted (ping)
        msg_id, last_ts, sig = await db.get_alert_state(chat_id)
        assert msg_id is not None and last_ts > 0

        # Due again, identical content -> no new message, no edit (no-op).
        await db.set_alert_state(chat_id, msg_id, 0, sig)
        await bot.alert_job(ctx)
        assert len(rb.sent) == 1 and rb.edited == []

    @pytest.mark.asyncio
    async def test_quiet_refresh_edits_in_place(self, tmp_db, monkeypatch):
        ref = {"opps": [_opp("c1", 100.0)]}
        bot, chat_id = await self._setup(monkeypatch, ref)
        rb = _RecordingBot()
        ctx = self._ctx(rb)

        await bot.alert_job(ctx)
        msg_id, _, sig = await db.get_alert_state(chat_id)

        # Pool nudged <25% (no re-alert) but the displayed figure changed ->
        # edit the same message in place, don't send a new one.
        ref["opps"] = [_opp("c1", 110.0)]
        await db.set_alert_state(chat_id, msg_id, 0, sig)  # make it due again
        await bot.alert_job(ctx)
        assert len(rb.sent) == 1
        assert rb.edited and rb.edited[-1][1] == msg_id

    @pytest.mark.asyncio
    async def test_interval_gate_skips(self, tmp_db, monkeypatch):
        ref = {"opps": [_opp("c1", 100.0)]}
        bot, chat_id = await self._setup(monkeypatch, ref)
        rb = _RecordingBot()
        ctx = self._ctx(rb)

        await bot.alert_job(ctx)
        before = len(rb.sent) + len(rb.edited)
        # state.last_ts is fresh -> within interval -> skipped entirely.
        await bot.alert_job(ctx)
        assert len(rb.sent) + len(rb.edited) == before

    @pytest.mark.asyncio
    async def test_new_market_reposts(self, tmp_db, monkeypatch):
        ref = {"opps": [_opp("c1", 100.0)]}
        bot, chat_id = await self._setup(monkeypatch, ref)
        rb = _RecordingBot()
        ctx = self._ctx(rb)

        await bot.alert_job(ctx)
        old_id, _, sig = await db.get_alert_state(chat_id)

        # A genuinely new market enters the board -> delete old, send fresh (ping).
        ref["opps"] = [_opp("c1", 100.0), _opp("c2", 100.0, rating=80.0)]
        await db.set_alert_state(chat_id, old_id, 0, sig)
        await bot.alert_job(ctx)
        assert rb.deleted == [(chat_id, old_id)]
        assert len(rb.sent) == 2


class TestRevokeDisablesAlerts:
    """Regression: /admin revoke must stop alert_job() pushes immediately,
    not just lock out interactive commands (owner-reported gap)."""

    @pytest.mark.asyncio
    async def test_revoke_by_chat_id_disables_filters(self, tmp_db):
        await db.init()
        chat_id = 111
        await db.upsert_user(chat_id)
        await db.create_invite_codes(["ABC123"])
        assert await db.use_invite_code("ABC123", chat_id) == "ok"
        assert chat_id in await db.enabled_users()

        removed = await db.revoke_by_chat_id(chat_id)
        assert removed is True
        assert await db.is_user_allowed(chat_id) is False
        # The real bug: filters.enabled must also flip to 0, or alert_job()
        # (which only reads enabled_users(), never re-checks invite access)
        # keeps pushing the background board to a revoked user.
        assert chat_id not in await db.enabled_users()

    @pytest.mark.asyncio
    async def test_revoke_by_code_disables_filters(self, tmp_db):
        await db.init()
        chat_id = 222
        await db.upsert_user(chat_id)
        await db.create_invite_codes(["XYZ789"])
        assert await db.use_invite_code("XYZ789", chat_id) == "ok"
        assert chat_id in await db.enabled_users()

        uid = await db.revoke_by_code("XYZ789")
        assert uid == chat_id
        assert await db.is_user_allowed(chat_id) is False
        assert chat_id not in await db.enabled_users()

    @pytest.mark.asyncio
    async def test_revoke_by_chat_id_no_codes_still_returns_false(self, tmp_db):
        await db.init()
        # A chat_id that never redeemed a code: no codes to remove, but the
        # UPDATE is harmless (no matching filters row either).
        assert await db.revoke_by_chat_id(999) is False

    @pytest.mark.asyncio
    async def test_revoke_by_code_unknown_code_returns_none(self, tmp_db):
        await db.init()
        assert await db.revoke_by_code("NOPE00") is None
