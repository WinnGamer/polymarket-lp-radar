"""Filter controls and updates."""

from __future__ import annotations

from dataclasses import replace

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.ext import (
    ContextTypes,
)

from .. import categories, config, db
from ..config import PRESETS
from ..scanner import (
    rating_tier,
)
from .access import _gate
from .common import _send_or_edit
from .main_screen import _show_main
from .messages import PRESETS_TEXT

# Allowed values each filter steps through with the −/＋ buttons.
LADDERS: dict[str, list[float]] = {
    "min_lp_pool": [1, 5, 10, 25, 50, 100, 200, 500, 1000],
    "max_spread": [1, 2, 3, 4, 5],
    "max_min_shares": [20, 50, 100, 250, 500, 1000, 2000, 5000],
    "min_price": [0.01, 0.05, 0.10, 0.15, 0.20, 0.30, 0.40, 0.50],
    "max_price": [0.50, 0.60, 0.70, 0.80, 0.85, 0.90, 0.95, 0.99],
    "min_rating": [0, 38, 52, 66, 80],
    "min_hours_to_close": [0, 2, 6, 12, 24, 48, 72, 168],
    # Minimum realistic payout ($/day). 0 = off. $1 mirrors Polymarket's payout
    # floor (below it you're paid nothing); higher values hide marginal markets.
    "min_expected_payout": [0, 1, 2, 5, 10, 25, 50, 100],
    # Competition ceiling: 0=off, then None / Low / Mild / Medium / High. A
    # market passes only if its measured crowdedness is at or below the pick;
    # unmeasured (n/a) markets are hidden while this is on (see passes_competition).
    "max_competition": [0, 1, 2, 3, 4, 5],
    "top_n": [5, 10, 15, 20],
    # Digest cadence in seconds: every 5m / 15m / 30m / 1h / 3h / 6h. 5 min is
    # the floor — the shared market cache only refreshes every SCAN_INTERVAL_SEC
    # (~3 min), so a tighter interval would just re-show identical data.
    "alert_interval_sec": [300, 900, 1800, 3600, 10800, 21600],
}


def _interval_label(sec: float) -> str:
    """Human cadence label, e.g. '30m' or '6h'."""
    sec = int(sec)
    if sec < 3600:
        return f"{sec // 60}m"
    return f"{sec // 3600}h"


def _step_filter(key: str, cur: float, direction: int) -> float:
    """Return the next/previous ladder value relative to ``cur``."""
    ladder = LADDERS[key]
    if direction > 0:
        higher = [v for v in ladder if v > cur + 1e-9]
        return float(higher[0] if higher else ladder[-1])
    lower = [v for v in ladder if v < cur - 1e-9]
    return float(lower[-1] if lower else ladder[0])


def _rating_label(v: float) -> str:
    """Human label for a min_rating value: 'off' or 'tier+ emoji'."""
    if v <= 0:
        return "off"
    tier, emoji = rating_tier(v)
    return f"{emoji} {tier}+"


# Competition-ceiling labels for the max_competition stepper (0 = off).
_COMP_FILTER_LABELS = {0: "off", 1: "None", 2: "Low", 3: "Mild", 4: "Medium", 5: "High"}


def _comp_filter_label(v: float) -> str:
    """Human label for the max_competition ceiling ('off' / 'None only' / '≤ Low' …)."""
    lvl = _COMP_FILTER_LABELS.get(int(v), "off")
    if lvl == "off":
        return "off"
    if lvl == "None":
        return "None only"  # ceiling of None = only empty-book markets
    return f"≤ {lvl}"


def _min_close_label(f) -> str:
    return "off" if f.min_hours_to_close == 0 else f"≥{f.min_hours_to_close:g}h"


def _payout_label(f) -> str:
    return "off" if f.min_expected_payout <= 0 else f"≥${f.min_expected_payout:g}/day"


def _filters_text(f) -> str:
    """Summary for the (flat) filters screen. Every knob lives here; only Term
    and Category open a picker. Alerts are summarised so full state is visible."""
    cat = f"{categories.emoji_for(f.category)} {f.category}" if f.category else "All"
    term = config.term_label(f.term) if f.term else "Any"
    return (
        "🎛 <b>Filters</b>\n\n"
        f"⭐ Min rating: <b>{_rating_label(f.min_rating)}</b>\n"
        f"💰 Min pool: <b>${f.min_lp_pool:g}/day</b>\n"
        f"💵 Min payout: <b>{_payout_label(f)}</b> · "
        f"👥 Max competition: <b>{_comp_filter_label(f.max_competition)}</b>\n"
        f"📐 Max spread: <b>≤{f.max_spread:g}¢</b> · "
        f"📦 Max min-shares: <b>≤{f.max_min_shares:g}</b>\n"
        f"💵 Price band: <b>{f.min_price:g} – {f.max_price:g}</b>\n"
        f"🗓 Term: <b>{term}</b> · ⏳ min close <b>{_min_close_label(f)}</b>\n"
        f"🏷 Category: <b>{cat}</b>\n"
        f"🔢 Show top: <b>{f.top_n:g}</b>\n\n"
        f"{'🔔' if f.enabled else '🔕'} Alerts: <b>{'ON' if f.enabled else 'OFF'}</b>"
        f" · every {_interval_label(f.alert_interval_sec)}\n\n"
        "Tap a row to adjust."
    )


def _alerts_text(f) -> str:
    return (
        "🔔 <b>Alerts</b>\n\n"
        f"Status: <b>{'ON 🔔' if f.enabled else 'OFF 🔕'}</b>\n"
        f"Refresh: <b>every {_interval_label(f.alert_interval_sec)}</b>\n\n"
        "When ON, I keep <b>one self-updating board</b> of your top "
        "opportunities. Routine refreshes edit that same message in place — no "
        "spam, your menu stays put — and a genuinely new market re-posts it so "
        "it pings.\n\n"
        "Tap the button to turn alerts on/off, or −/＋ to change how often the "
        "board refreshes."
    )


def _stepper_row(key: str, label: str) -> list[InlineKeyboardButton]:
    """A ➖ [label] ➕ row that adjusts filter ``key`` via the f: callback."""
    return [
        InlineKeyboardButton("➖", callback_data=f"f:{key}:-"),
        InlineKeyboardButton(label, callback_data="noop"),
        InlineKeyboardButton("➕", callback_data=f"f:{key}:+"),
    ]


def _filters_kb(f) -> InlineKeyboardMarkup:
    """One flat screen with every knob. Steppers inline; only Term and
    Category open a picker (they need a list that won't fit on a row)."""
    return InlineKeyboardMarkup(
        [
            # Master filter first, then the two "money" knobs (pool + your cut).
            _stepper_row("min_rating", f"⭐ Min rating: {_rating_label(f.min_rating)}"),
            _stepper_row("min_lp_pool", f"💰 Min pool: ${f.min_lp_pool:g}/day"),
            _stepper_row("min_expected_payout", f"💵 Min payout: {_payout_label(f)}"),
            _stepper_row(
                "max_competition", f"👥 Max competition: {_comp_filter_label(f.max_competition)}"
            ),
            # Qualification mechanics: reward-zone width and capital to lock.
            _stepper_row("max_spread", f"📐 Max spread: ≤{f.max_spread:g}¢"),
            _stepper_row("max_min_shares", f"📦 Max min-shares: ≤{f.max_min_shares:g}"),
            # Price band — both bounds inline.
            _stepper_row("min_price", f"💵 Min price: ≥{f.min_price:g}"),
            _stepper_row("max_price", f"💵 Max price: ≤{f.max_price:g}"),
            # Classification pickers (open a sub-screen with a list).
            [
                InlineKeyboardButton(
                    f"🗓 Term: {config.term_label(f.term) if f.term else 'Any'}",
                    callback_data="menu:term",
                )
            ],
            [InlineKeyboardButton(f"🏷 Category: {f.category or 'All'}", callback_data="menu:cat")],
            # Top N controls the *display* (how many cards), not which markets
            # qualify — so it sits with the Scan action, away from the filters.
            _stepper_row("top_n", f"🔢 Show top: {f.top_n:g}"),
            [
                InlineKeyboardButton("⚡ Presets", callback_data="menu:presets"),
                InlineKeyboardButton("🔍 Scan", callback_data="act:scan"),
            ],
            [InlineKeyboardButton("🏠 Menu", callback_data="menu:main")],
        ]
    )


def _alerts_kb(f) -> InlineKeyboardMarkup:
    toggle = "🔔 Alerts: ON" if f.enabled else "🔕 Alerts: OFF"
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton(toggle, callback_data="act:toggle:alerts")],
            _stepper_row(
                "alert_interval_sec", f"⏱ Alert every: {_interval_label(f.alert_interval_sec)}"
            ),
            [InlineKeyboardButton("🏠 Menu", callback_data="menu:main")],
        ]
    )


def _presets_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🪙 Low-bankroll", callback_data="p:low-bankroll")],
            [InlineKeyboardButton("⚖️ Balanced", callback_data="p:balanced")],
            [InlineKeyboardButton("🐳 High-pool", callback_data="p:high-pool")],
            [InlineKeyboardButton("🏠 Menu", callback_data="menu:main")],
        ]
    )


def _category_kb(f) -> InlineKeyboardMarkup:
    """Picker: 'All' + every category, 2 per row. ✓ marks the active one."""

    def label(name: str) -> str:
        shown = name or "All"
        emoji = categories.emoji_for(name) if name else "🌐"
        check = " ✓" if name == f.category else ""
        return f"{emoji} {shown}{check}"

    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(label(""), callback_data="c:all")]
    ]
    names = categories.CATEGORY_NAMES
    for i in range(0, len(names), 2):
        rows.append(
            [
                InlineKeyboardButton(label(names[j]), callback_data=f"c:{j}")
                for j in range(i, min(i + 2, len(names)))
            ]
        )
    rows.append([InlineKeyboardButton("⬅️ Back to filters", callback_data="menu:filters")])
    return InlineKeyboardMarkup(rows)


def _term_kb(f) -> InlineKeyboardMarkup:
    """Picker: 'Any' + each duration group, one per row. ✓ marks the active one."""
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(f"🌐 Any{' ✓' if not f.term else ''}", callback_data="t:any")]
    ]
    for key in config.TERM_ORDER:
        check = " ✓" if key == f.term else ""
        rows.append(
            [InlineKeyboardButton(f"🗓 {config.term_label(key)}{check}", callback_data=f"t:{key}")]
        )
    # The fine time floor lives with the coarse duration picker — both are the
    # "when does it close" axis, so they share one screen.
    rows.append(_stepper_row("min_hours_to_close", f"⏳ Min close: {_min_close_label(f)}"))
    rows.append([InlineKeyboardButton("⬅️ Back to filters", callback_data="menu:filters")])
    return InlineKeyboardMarkup(rows)


async def _show_filters(update: Update, f) -> None:
    await _send_or_edit(update, _filters_text(f), _filters_kb(f))


async def _show_alerts(update: Update, f) -> None:
    await _send_or_edit(update, _alerts_text(f), _alerts_kb(f))


# Which sub-screen each stepper key lives on, so an f: step re-renders the
# screen the user is actually on. Most knobs are flat on the Filters screen
# (the default); only the time floor (Term picker) and the alert cadence live
# on their own screens.
_FILTER_SCREEN = {
    "min_hours_to_close": "term",
    "alert_interval_sec": "alerts",
}


async def _show_filter_screen(update: Update, key: str, f) -> None:
    screen = _FILTER_SCREEN.get(key, "filters")
    if screen == "term":
        await _show_terms(update, f)
    elif screen == "alerts":
        await _show_alerts(update, f)
    else:
        await _show_filters(update, f)


async def _show_presets(update: Update) -> None:
    await _send_or_edit(update, PRESETS_TEXT, _presets_kb())


async def _show_categories(update: Update, f) -> None:
    cur = f.category or "All"
    await _send_or_edit(
        update,
        "🏷 <b>Category</b>\n\nShow only markets in one category, or "
        f"<b>All</b> for everything.\n\nCurrent: <b>{cur}</b>",
        _category_kb(f),
    )


async def _show_terms(update: Update, f) -> None:
    cur = config.term_label(f.term) if f.term else "Any"
    await _send_or_edit(
        update,
        "🗓 <b>Term</b>\n\nShow only markets in one duration band (by time "
        "until the market closes), or <b>Any</b> for all:\n\n"
        "• <b>Closing soon</b> — &lt;6h\n"
        "• <b>Short</b> — ≤3 days\n"
        "• <b>Medium</b> — 3–14 days\n"
        "• <b>Long</b> — 2 weeks–2 months\n"
        "• <b>Open-ended</b> — &gt;2 months / no end date\n\n"
        f"Current: <b>{cur}</b>\n\n"
        f"⏳ <b>Min close: {_min_close_label(f)}</b> — also drop any market "
        "closing sooner than this, so you have time to accumulate rewards.",
        _term_kb(f),
    )


async def cmd_filters(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    f = await db.get_filters(chat_id)
    await update.effective_message.reply_text(
        _filters_text(f), reply_markup=_filters_kb(f), parse_mode=ParseMode.HTML
    )


async def cmd_presets(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    await update.effective_message.reply_text(
        PRESETS_TEXT, reply_markup=_presets_kb(), parse_mode=ParseMode.HTML
    )


async def filter_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    data = q.data or ""
    chat_id = update.effective_chat.id
    if data.startswith("t:"):
        sel = data[2:]
        new_term = "" if sel == "any" else sel
        if new_term and new_term not in config.TERMS:
            await q.answer()
            return
        await db.set_term(chat_id, new_term)
        await q.answer(f"Term: {config.term_label(new_term) if new_term else 'Any'} ✅")
        await _show_terms(update, await db.get_filters(chat_id))
        return

    if data.startswith("c:"):
        sel = data[2:]
        if sel == "all":
            new_cat = ""
        else:
            try:
                new_cat = categories.CATEGORY_NAMES[int(sel)]
            except (ValueError, IndexError):
                await q.answer()
                return
        await db.set_category(chat_id, new_cat)
        await q.answer(f"Category: {new_cat or 'All'} ✅")
        await _show_categories(update, await db.get_filters(chat_id))
        return

    if data.startswith("act:toggle"):
        parts = data.split(":")
        origin = parts[2] if len(parts) > 2 else "main"
        f = await db.get_filters(chat_id)
        newv = not f.enabled
        await db.set_filter(chat_id, "enabled", float(newv))
        await q.answer("🔔 Alerts ON" if newv else "🔕 Alerts OFF")
        f = await db.get_filters(chat_id)
        if origin == "alerts":
            await _show_alerts(update, f)
        elif origin == "filters":
            await _show_filters(update, f)
        else:
            await _show_main(update, f)
        return

    if data.startswith("f:"):
        _, key, sign = data.split(":")
        f = await db.get_filters(chat_id)
        cur = float(getattr(f, key))
        newv = _step_filter(key, cur, 1 if sign == "+" else -1)
        # keep the price band coherent
        if key == "min_price" and newv >= f.max_price:
            await q.answer("Min price must stay below max")
            return
        if key == "max_price" and newv <= f.min_price:
            await q.answer("Max price must stay above min")
            return
        await db.set_filter(chat_id, key, newv)
        await q.answer(f"{key} = {newv:g}")
        await _show_filter_screen(update, key, await db.get_filters(chat_id))
        return

    if data.startswith("p:"):
        name = data[2:]
        if name in PRESETS:
            cur = await db.get_filters(chat_id)
            p = replace(
                PRESETS[name],
                enabled=cur.enabled,
                category=cur.category,
                min_hours_to_close=cur.min_hours_to_close,
                term=cur.term,
                top_n=cur.top_n,
            )
            await db.set_filters(chat_id, p)
            await q.answer(f"Applied '{name}' ✅")
            await _show_filters(update, await db.get_filters(chat_id))
        else:
            await q.answer()
        return

    await q.answer()
