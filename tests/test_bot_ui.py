"""Tests for the inline-keyboard UI helpers in bot.py."""
import time
from types import SimpleNamespace

from app.config import PRESETS, TERM_ORDER, Filters
from app.scanner import Opportunity, dedupe_by_event
from app.telegram.filters import (
    _FILTER_SCREEN,
    LADDERS,
    _alerts_kb,
    _alerts_text,
    _filters_kb,
    _filters_text,
    _interval_label,
    _step_filter,
    _term_kb,
)
from app.telegram.keyboards import _owner_panel_text, _paid_kb
from app.telegram.main_screen import _main_menu_kb
from app.telegram.messages import _fmt_ttc, _main_text, _opp_block, _opps_message
from app.telegram.scanner import (
    DEDUPE_HEAD,
    _board_actions_kb,
    _enrich_head,
    _farmable,
    _scan_actions_kb,
)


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
        assert "https://polymarket.com/event/big-event?via=winngamerx" in block

    def test_block_no_link_without_slug(self):
        block = _opp_block(self._opp(slug=""), 1)
        assert "🔗 Open market" not in block

    def test_block_shows_book_spread_when_measured(self):
        o = self._opp()
        o.book_spread = 0.03
        block = _opp_block(o, 1)
        assert "book 3¢" in block

    def test_block_hides_book_spread_when_not_fetched(self):
        # Book not fetched (book_state None) → no ↔ field at all.
        o = self._opp(comp=None)
        o.book_spread = None
        o.book_state = None
        block = _opp_block(o, 1)
        assert "↔" not in block

    def test_block_shows_ask_only(self):
        # One-sided book (only asks resting) → label the resting side.
        o = self._opp(comp=0.0)
        o.book_spread = None
        o.book_state = "ask_only"
        block = _opp_block(o, 1)
        assert "↔ ask-only" in block and "book" not in block

    def test_block_flags_wide_book_spread(self):
        # A dislocated book (very wide live spread) gets a ⚠️ next to the number.
        o = self._opp()
        o.book_spread = 0.74
        block = _opp_block(o, 1)
        assert "↔ book 74¢ ⚠️" in block
        # a tight spread has no warning
        o2 = self._opp()
        o2.book_spread = 0.03
        assert "⚠️" not in _opp_block(o2, 1)

    def test_block_shows_bid_only(self):
        o = self._opp(comp=0.0)
        o.book_spread = None
        o.book_state = "bid_only"
        block = _opp_block(o, 1)
        assert "↔ bid-only" in block

    def test_block_shows_dash_when_book_empty(self):
        # Book measured but nothing on either side → dash placeholder.
        o = self._opp(comp=0.0)
        o.book_spread = None
        o.book_state = "empty"
        block = _opp_block(o, 1)
        assert "↔ book —" in block

    def test_block_shows_realistic_earnings(self):
        # The card surfaces your realistic cut (est_daily), not just the pool.
        block = _opp_block(self._opp(), 1)
        assert "🫰 ~$380/day you" in block

    def test_block_flags_below_payout_floor(self):
        # A cut under $1/day pays $0 — the card must flag it, not hide it.
        o = self._opp()
        o.est_daily = 0.65
        block = _opp_block(o, 1)
        assert "$0.65" in block
        assert "⚠️pays $0" in block
        assert "you" not in block.split("📐")[0]  # no "you" tag when it pays $0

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
    def test_min_shares_filter_can_target_twenty_share_markets(self):
        assert LADDERS["max_min_shares"][0] == 20

    def test_low_bankroll_is_minimal_footprint(self):
        p = PRESETS["low-bankroll"]
        assert p.max_min_shares == 50          # minimal qualifying size (the real capital lever)
        assert p.max_spread == 5               # widest reward zone (most permissive)
        # Price is NOT capped: two-sided quoting locks ~min_size $ at ANY price,
        # so a low-price cap saved no capital and wrongly excluded the coin-flip
        # (~0.50) daily Up/Down markets — the low-bankroll bread-and-butter.
        assert p.min_price <= 0.50 <= p.max_price  # 0.50 coin-flip markets pass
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

    def test_paid_panel_is_visible_only_when_explicitly_requested(self):
        normal = [b.callback_data for row in _main_menu_kb(
            Filters()).inline_keyboard for b in row]
        owner = [b.callback_data for row in _main_menu_kb(
            Filters(), paid_owner=True).inline_keyboard for b in row]
        assert "menu:paid" not in normal
        assert "menu:paid" in owner

    def test_owner_menu_uses_personal_auto_farm_copy(self):
        assert "Auto-farm" in _main_text(paid_owner=True)
        assert "Read-only" in _main_text(paid_owner=False)

    def test_paid_panel_exposes_only_scan_or_guarded_stop(self):
        paused = type("Status", (), {"active": False})()
        cbs = [b.callback_data for line in _paid_kb(paused).inline_keyboard
               for b in line]
        assert "act:scan" in cbs
        assert not any((value or "").startswith("paid:ttl") for value in cbs)
        assert not any((value or "").startswith("paid:authorize") for value in cbs)

        active = type("Status", (), {"active": True})()
        active_cbs = [b.callback_data for line in _paid_kb(active).inline_keyboard
                      for b in line]
        assert "paid:stop" in active_cbs

        confirm_cbs = [
            b.callback_data for line in _paid_kb(
                confirm="farm", nonce="abc").inline_keyboard for b in line]
        assert "paid:farm:yes:abc" in confirm_cbs

    def test_filters_text_shows_term(self):
        assert "Any" in _filters_text(Filters(term=""))
        assert "Medium" in _filters_text(Filters(term="medium"))

    def test_top_n_ladder_and_steps(self):
        assert LADDERS["top_n"] == [5, 10, 15, 20]
        assert _step_filter("top_n", 5, +1) == 10
        assert _step_filter("top_n", 20, +1) == 20   # clamps at top
        assert _step_filter("top_n", 5, -1) == 5      # clamps at bottom

    def test_filters_kb_is_flat_with_all_knobs(self):
        # One flat screen: every stepper inline, only Term + Category open a
        # picker. No Advanced / Price sub-screens any more.
        kb = _filters_kb(Filters(top_n=15))
        flat = [(b.text, b.callback_data) for row in kb.inline_keyboard for b in row]
        texts = [t for t, _ in flat]
        cbs = [c for _, c in flat]
        assert any("Show top: 15" in t for t in texts)
        assert any("Min payout" in t for t in texts)
        assert any("Max spread" in t for t in texts)            # max spread inline
        assert any("Max min-shares" in t for t in texts)        # min-shares inline
        # price bounds are steppers right on the screen now, not a sub-screen
        assert "f:min_price:+" in cbs and "f:max_price:-" in cbs
        assert "menu:advanced" not in cbs and "menu:price" not in cbs
        # Term + Category still open pickers
        assert "menu:term" in cbs and "menu:cat" in cbs
        # min close stays on the Term screen, not the flat list
        assert not any("Min close" in t for t in texts)
        # alerts toggle/cadence don't live on the filters screen
        assert not any((c or "").startswith("f:alert_interval_sec") for c in cbs)

    def test_max_competition_ladder_and_label(self):
        from app.telegram.filters import _comp_filter_label
        assert LADDERS["max_competition"] == [0, 1, 2, 3, 4, 5]
        assert _comp_filter_label(0) == "off"
        assert _comp_filter_label(1) == "None only"
        assert _comp_filter_label(2) == "≤ Low"
        assert _comp_filter_label(5) == "≤ High"

    def test_filters_kb_has_max_competition_stepper(self):
        kb = _filters_kb(Filters())
        cbs = [b.callback_data for row in kb.inline_keyboard for b in row]
        assert "f:max_competition:+" in cbs and "f:max_competition:-" in cbs

    def test_alerts_kb_toggle_and_cadence(self):
        flat = [(b.text, b.callback_data)
                for row in _alerts_kb(Filters(enabled=True)).inline_keyboard for b in row]
        cbs = [c for _, c in flat]
        assert "act:toggle:alerts" in cbs
        assert any((c or "").startswith("f:alert_interval_sec") for c in cbs)
        assert "menu:main" in cbs
        # toggle label reflects state
        off = [b.text for row in _alerts_kb(Filters(enabled=False)).inline_keyboard for b in row]
        assert any("OFF" in t for t in off)

    def test_filter_screen_map_routes_moved_keys(self):
        # Only the time floor (Term screen) and alert cadence (Alerts screen)
        # live off the flat Filters screen; everything else defaults to filters.
        assert _FILTER_SCREEN["min_hours_to_close"] == "term"
        assert _FILTER_SCREEN["alert_interval_sec"] == "alerts"
        for key in ("max_spread", "max_min_shares", "min_price", "max_price",
                    "min_lp_pool", "top_n", "min_expected_payout", "min_rating"):
            assert key not in _FILTER_SCREEN

    def test_alerts_text_and_interval_label(self):
        assert _interval_label(1800) == "30m" and _interval_label(21600) == "6h"
        on = _alerts_text(Filters(enabled=True, alert_interval_sec=1800))
        assert "ON" in on and "30m" in on

    def test_main_menu_alerts_entry_navigates(self):
        cbs = [b.callback_data
               for row in _main_menu_kb(Filters()).inline_keyboard for b in row]
        assert "menu:alerts" in cbs

    def test_filters_text_shows_all_knobs_and_alerts(self):
        txt = _filters_text(Filters(top_n=20, min_hours_to_close=0))
        assert "Show top" in txt and "20" in txt
        assert "Max spread" in txt        # mechanics now on the flat screen
        assert "Max min-shares" in txt
        assert "Alerts" in txt            # alert state summarised inline

    def test_scan_actions_kb(self):
        flat = [(b.text, b.callback_data)
                for row in _scan_actions_kb().inline_keyboard for b in row]
        cbs = [c for _, c in flat]
        assert "act:rescan" in cbs and "menu:filters" in cbs and "menu:main" in cbs

    def test_owner_farm_button_honours_max_min_shares_filter(self):
        opp = Opportunity(condition_id="c", question="farm", slug="farm", pool=100,
                          max_spread=4, min_size=200, price=.5, competition=1,
                          est_daily=10, rating=70)
        assert _farmable(opp, Filters(max_min_shares=200, min_rating=52))
        assert not _farmable(opp, Filters(max_min_shares=100, min_rating=52))
        kb = _scan_actions_kb([opp], paid_owner=True,
                              filters=Filters(max_min_shares=200, min_rating=52))
        assert any(button.callback_data == "paid:select:1"
                   for row in kb.inline_keyboard for button in row)
        board = _board_actions_kb([opp], paid_owner=True,
                                  filters=Filters(max_min_shares=200, min_rating=52))
        assert any(button.callback_data == "paid:select:1"
                   for row in board.inline_keyboard for button in row)

    def test_owner_farm_button_keeps_owner_choice_for_one_sided_book(self):
        opp = Opportunity(condition_id="c", question="farm", slug="farm", pool=100,
                          max_spread=4, min_size=20, price=.5, competition=1,
                          est_daily=10, rating=70, book_state="ask_only")
        filters = Filters(max_min_shares=20, min_rating=52)
        assert _farmable(opp, filters)
        kb = _scan_actions_kb([opp], paid_owner=True, filters=filters)
        assert any((button.callback_data or "").startswith("paid:select:")
                   for row in kb.inline_keyboard for button in row)

    def test_owner_farm_button_uses_the_selected_rating_floor(self):
        opp = Opportunity(condition_id="c", question="farm", slug="farm", pool=100,
                          max_spread=4, min_size=20, price=.5, competition=1,
                          est_daily=10, rating=40)
        assert _farmable(opp, Filters(max_min_shares=20, min_rating=38))
        assert not _farmable(opp, Filters(max_min_shares=20, min_rating=52))

    def test_owner_farm_button_honours_price_band(self):
        opp = Opportunity(condition_id="c", question="farm", slug="farm", pool=100,
                          max_spread=4, min_size=20, price=.70, competition=1,
                          est_daily=10, rating=70)
        filters = Filters(min_price=.40, max_price=.60, max_min_shares=20)
        assert not _farmable(opp, filters)
        kb = _scan_actions_kb([opp], paid_owner=True, filters=filters)
        assert not any((button.callback_data or "").startswith("paid:select:")
                       for row in kb.inline_keyboard for button in row)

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


class TestOwnerFarmPanel:
    def test_terminal_status_is_rendered_as_paused_not_running(self):
        status = SimpleNamespace(state="PAUSED", question="market", rating=39.8,
                                 expected_daily=3.05,
                                 reason="base safety floor")
        text = _owner_panel_text(status)
        assert "State: <b>PAUSED</b>" in text
        assert "RUNNING" not in text


class TestHelpText:
    def test_help_fits_single_message(self):
        # HELP is one message edited in place, so leaving Help doesn't strand a
        # second page. Telegram rejects >4096 UTF-16 units (emoji count as 2),
        # so it must stay comfortably under that cap.
        from app.telegram.messages import HELP_TEXT
        u16 = len(HELP_TEXT.encode("utf-16-le")) // 2
        assert u16 < 4096, f"HELP is {u16} UTF-16 units, over Telegram's 4096 cap"
        assert "Auto-farm" in HELP_TEXT
        assert "Farm stats" in HELP_TEXT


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
