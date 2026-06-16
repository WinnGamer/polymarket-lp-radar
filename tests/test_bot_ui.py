"""Tests for the inline-keyboard UI helpers in bot.py."""
from app.bot import LADDERS, _step_filter, _opp_card, _filters_text, _main_menu_kb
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

    def test_card_has_buttons_when_slug(self):
        text, kb = _opp_card(self._opp(slug="abc"))
        assert "$1,140/day" in text and "est. ≈" not in text
        assert kb is not None
        rewards, market = kb.inline_keyboard[0]
        # rewards button searches /rewards by event title (falls back to question)
        assert rewards.url.startswith("https://polymarket.com/rewards?q=")
        assert "Will%20X%20happen" in rewards.url
        # market button falls back to /market/<slug> without event info
        assert market.url.endswith("/market/abc")

    def test_card_uses_event_info_when_present(self):
        _, kb = _opp_card(self._opp(slug="abc", event_title="Big Event",
                                    event_slug="big-event"))
        rewards, market = kb.inline_keyboard[0]
        assert "q=Big%20Event" in rewards.url
        assert market.url == "https://polymarket.com/event/big-event/abc"

    def test_card_no_button_without_slug(self):
        _, kb = _opp_card(self._opp(slug=""))
        assert kb is None

    def test_spread_is_floored(self):
        text, _ = _opp_card(self._opp())
        assert "≤2¢" in text  # 2.5 -> 2


class TestKeyboards:
    def test_main_menu_toggle_label_reflects_state(self):
        on = _main_menu_kb(Filters(enabled=True))
        off = _main_menu_kb(Filters(enabled=False))
        assert "ON" in on.inline_keyboard[2][0].text
        assert "OFF" in off.inline_keyboard[2][0].text

    def test_filters_text_shows_competition_off(self):
        assert "off" in _filters_text(Filters(max_competition=0)).lower()
