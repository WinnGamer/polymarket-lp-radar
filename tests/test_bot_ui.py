"""Tests for the inline-keyboard UI helpers in bot.py."""
from app.bot import (LADDERS, _step_filter, _opp_block, _opps_message,
                     _rewards_query, _filters_text, _main_menu_kb)
from app.config import Filters
from app.scanner import Opportunity


class TestStepFilter:
    def test_inc_moves_to_next_ladder_value(self):
        assert _step_filter("max_spread", 4, +1) == 5

    def test_dec_moves_to_prev_ladder_value(self):
        assert _step_filter("max_spread", 4, -1) == 3

    def test_inc_clamps_at_top(self):
        top = LADDERS["max_spread"][-1]
        assert _step_filter("max_spread", top, +1) == top

    def test_dec_clamps_at_bottom(self):
        bottom = LADDERS["min_lp_pool"][0]
        assert _step_filter("min_lp_pool", bottom, -1) == bottom

    def test_snaps_from_off_ladder_value(self):
        # 0.07 is not on the price ladder; +1 should jump to the next higher rung
        assert _step_filter("min_price", 0.07, +1) == 0.10
        assert _step_filter("min_price", 0.07, -1) == 0.05


class TestOppCard:
    def _opp(self, slug="my-market", comp=None, event_title="", event_slug=""):
        return Opportunity(
            condition_id="c", question="Will X happen?", slug=slug, pool=1140.0,
            max_spread=2.5, min_size=250.0, price=0.5, competition=comp, est_daily=380.0,
            event_title=event_title, event_slug=event_slug,
        )

    def test_block_has_links_when_slug(self):
        block = _opp_block(self._opp(slug="abc"), 1)
        assert "$1,140/day" in block and "est. ≈" not in block
        # rewards link searches /rewards (falls back to question without event)
        assert 'href="https://polymarket.com/rewards?q=' in block
        assert "🏆 Rewards" in block
        # market link falls back to /market/<slug> without event info
        assert "/market/abc" in block

    def test_block_uses_event_info_when_present(self):
        block = _opp_block(self._opp(slug="abc", event_title="Big Event",
                                     event_slug="big-event"), 2)
        assert "q=Big%20Event" in block
        assert "https://polymarket.com/event/big-event/abc" in block

    def test_block_no_links_without_slug(self):
        block = _opp_block(self._opp(slug=""), 1)
        assert "🏆 Rewards" not in block and "🔗 Market" not in block

    def test_spread_is_floored(self):
        block = _opp_block(self._opp(), 1)
        assert "≤2¢" in block  # 2.5 -> 2

    def test_opps_message_packs_all_in_one(self):
        opps = [self._opp(slug=f"m{i}") for i in range(5)]
        msg = _opps_message(opps, "🎯 <b>Top 5</b>")
        # one message: header + every ranked entry present
        assert msg.startswith("🎯 <b>Top 5</b>")
        for i in range(1, 6):
            assert f"{i}. Rating" in msg


class TestRewardsQuery:
    def test_strips_parens_punct_and_trailing_segment(self):
        q = _rewards_query(
            "Counter-Strike: KOLESIE vs GenOne (BO3) - CCT Europe Series #4 Group Stage")
        assert q == "Counter Strike KOLESIE vs GenOne"

    def test_keeps_short_clean_title(self):
        assert _rewards_query("France vs. Senegal - Second Half Result") == "France vs Senegal"

    def test_fallback_when_all_stripped(self):
        assert _rewards_query("!!! ???") == "!!! ???"


class TestKeyboards:
    def test_main_menu_toggle_label_reflects_state(self):
        on = _main_menu_kb(Filters(enabled=True))
        off = _main_menu_kb(Filters(enabled=False))
        assert "ON" in on.inline_keyboard[2][0].text
        assert "OFF" in off.inline_keyboard[2][0].text

    def test_filters_text_shows_competition_off(self):
        assert "off" in _filters_text(Filters(max_competition=0)).lower()
