"""Tests for the inline-keyboard UI helpers in bot.py."""
import time

from app.bot import (LADDERS, _step_filter, _opp_block, _opps_message,
                     _filters_text, _fmt_ttc, _main_menu_kb, _term_kb,
                     _filters_kb, _scan_actions_kb, _enrich_head, DEDUPE_HEAD)
from app.config import Filters, TERM_ORDER, PRESETS
from app.scanner import Opportunity, dedupe_by_event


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

    def test_block_has_single_market_link_when_slug(self):
        block = _opp_block(self._opp(slug="abc"), 1)
        assert "$1,140/day" in block and "est. ≈" not in block
        # exactly one link, to the market page; rewards button removed
        assert "🔗 Open market" in block
        assert "🏆 Rewards" not in block
        assert block.count("<a href=") == 1
        # without event info it falls back to /market/<slug>
        assert "/market/abc" in block

    def test_block_uses_event_info_when_present(self):
        block = _opp_block(self._opp(slug="abc", event_title="Big Event",
                                     event_slug="big-event"), 2)
        assert "https://polymarket.com/event/big-event/abc" in block

    def test_block_no_link_without_slug(self):
        block = _opp_block(self._opp(slug=""), 1)
        assert "🔗 Open market" not in block

    def test_spread_is_floored(self):
        block = _opp_block(self._opp(), 1)
        assert "≤2¢" in block  # 2.5 -> 2

    def test_sub_hour_close_is_html_escaped(self):
        # A market closing in <1h must not emit a bare "<1h": the card renders
        # with parse_mode=HTML and Telegram reads "<1h" as an opening tag,
        # failing the whole send. Must be the escaped "&lt;1h".
        o = self._opp()
        o.end_date = time.time() + 1800  # 30 min -> hours_to_close < 1
        block = _opp_block(o, 1)
        assert "&lt;1h" in block
        assert "<1h" not in block

    def test_market_title_is_html_escaped(self):
        o = self._opp()
        o.question = "Will A < B & win?"
        block = _opp_block(o, 1)
        assert "Will A &lt; B &amp; win?" in block
        assert "A < B" not in block

    def test_opps_message_packs_all_in_one(self):
        opps = [self._opp(slug=f"m{i}") for i in range(5)]
        msg = _opps_message(opps, "🎯 <b>Top 5</b>")
        # one message: header + every ranked entry present
        assert msg.startswith("🎯 <b>Top 5</b>")
        for i in range(1, 6):
            assert f"{i}. Rating" in msg


class TestPresets:
    def test_low_bankroll_is_minimal_footprint(self):
        p = PRESETS["low-bankroll"]
        assert p.max_min_shares == 50          # minimal qualifying size
        assert p.max_spread == 5               # widest reward zone (most permissive)
        assert p.max_price <= 0.40             # cheap low-price outcomes
        assert p.min_rating == 0               # no rating floor (keep tiny pools)
        assert p.min_lp_pool <= 1              # include the small daily pools

    def test_presets_get_progressively_stricter_pool(self):
        assert (PRESETS["low-bankroll"].min_lp_pool
                < PRESETS["balanced"].min_lp_pool
                < PRESETS["high-pool"].min_lp_pool)


class TestDedupeByEvent:
    def _o(self, slug, eslug):
        return Opportunity(
            condition_id=slug, question="q", slug=slug, pool=100.0,
            max_spread=2.0, min_size=100.0, price=0.5, competition=None,
            est_daily=10.0, event_slug=eslug)

    def test_keeps_first_best_per_event(self):
        # input pre-sorted by rating desc; same event repeated must collapse
        opps = [self._o("a1", "ev-A"), self._o("a2", "ev-A"),
                self._o("b1", "ev-B"), self._o("a3", "ev-A")]
        out = dedupe_by_event(opps)
        assert [o.slug for o in out] == ["a1", "b1"]

    def test_falls_back_to_slug_without_event(self):
        opps = [self._o("s1", ""), self._o("s1", ""), self._o("s2", "")]
        out = dedupe_by_event(opps)
        assert [o.slug for o in out] == ["s1", "s2"]


class TestKeyboards:
    def test_main_menu_toggle_label_reflects_state(self):
        on = _main_menu_kb(Filters(enabled=True))
        off = _main_menu_kb(Filters(enabled=False))
        assert "ON" in on.inline_keyboard[2][0].text
        assert "OFF" in off.inline_keyboard[2][0].text

    def test_filters_text_shows_term(self):
        assert "Any" in _filters_text(Filters(term=""))
        assert "Medium" in _filters_text(Filters(term="medium"))

    def test_top_n_ladder_and_steps(self):
        assert LADDERS["top_n"] == [5, 10, 15, 20]
        assert _step_filter("top_n", 5, +1) == 10
        assert _step_filter("top_n", 20, +1) == 20   # clamps at top
        assert _step_filter("top_n", 5, -1) == 5      # clamps at bottom

    def test_filters_kb_has_top_n_and_close_row(self):
        flat = [b.text for row in _filters_kb(Filters(top_n=15)).inline_keyboard
                for b in row]
        assert any("Top: 15" in t for t in flat)
        assert any("Min close" in t for t in flat)
        # shows "off" when zero, hours otherwise
        assert any("off" in t for t in flat)
        flat_on = [b.text for row in _filters_kb(Filters(top_n=5, min_hours_to_close=24)).inline_keyboard
                   for b in row]
        assert any("≥24h" in t for t in flat_on)

    def test_filters_text_shows_top_and_hides_off_min_hours(self):
        txt = _filters_text(Filters(top_n=20, min_hours_to_close=0))
        assert "Show top" in txt and "20" in txt
        assert "Min time to close" not in txt          # hidden when off
        # ...but still surfaced when a power user sets it via /set
        assert "Min time to close" in _filters_text(Filters(min_hours_to_close=24))

    def test_scan_actions_kb(self):
        flat = [(b.text, b.callback_data)
                for row in _scan_actions_kb().inline_keyboard for b in row]
        cbs = [c for _, c in flat]
        assert "act:rescan" in cbs and "menu:filters" in cbs and "menu:main" in cbs

    def test_enrich_head_scales_with_top_n(self):
        assert _enrich_head(5) == DEDUPE_HEAD          # small N keeps the floor
        assert _enrich_head(20) == 40                  # large N widens the pool

    def test_term_kb_marks_active_and_lists_all(self):
        kb = _term_kb(Filters(term="long"))
        flat = [b.text for row in kb.inline_keyboard for b in row]
        # one row per group + Any + back
        assert any("Any" in t for t in flat)
        assert sum(t.endswith("✓") for t in flat) == 1
        assert any("Long ✓" in t for t in flat)
        for key in TERM_ORDER:
            assert any(key in (b.callback_data or "")
                       for row in kb.inline_keyboard for b in row)


class TestTimeToClose:
    def _opp(self, end_date):
        return Opportunity(
            condition_id="c", question="q", slug="s", pool=100.0,
            max_spread=2.0, min_size=100.0, price=0.5, competition=None,
            est_daily=10.0, end_date=end_date)

    def test_fmt_ttc_bands(self):
        assert _fmt_ttc(None) == ""
        assert _fmt_ttc(0.5) == "&lt;1h"  # HTML-escaped for parse_mode=HTML cards
        assert _fmt_ttc(5) == "5h"
        assert _fmt_ttc(72) == "3d"

    def test_card_always_shows_term_even_when_unknown(self):
        # known close time -> shows ⏳ relative
        assert "⏳" in _opp_block(self._opp(time.time() + 5 * 3600), 1)
        # unknown close time -> shows the open-ended marker, never blank
        assert "♾ no end date" in _opp_block(self._opp(0), 1)
