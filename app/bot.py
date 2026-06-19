"""Telegram bot: interactive inline-keyboard UI + the periodic alert job.

UX overview
-----------
* /start, /menu        → main menu (inline buttons)
* 🎛 Filters           → basic filters with −/＋ steppers; ⚙️ Advanced and
                         💵 Price band open their own sub-screens (no typing)
* ⚡ Presets           → one-tap preset application
* 🔔 Alerts            → own screen: on/off toggle + ⏱ refresh cadence
* 🔍 Scan now          → fresh top opportunities, each as a card with an
                         "Open on Polymarket" button
Slash commands (/set, /pause, /resume, /scan, /filters, /presets) still work
for power users.
"""
from __future__ import annotations

import html
import logging
import secrets
import time
from dataclasses import replace

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters as tg_filters,
)

from . import categories, config, db
from .config import PRESETS
from .polymarket import Polymarket
from .scanner import (Opportunity, dedupe_by_event, enrich_events, rating_tier,
                      scan, scan_fresh)

log = logging.getLogger("lpradar.bot")


# --- copy ---------------------------------------------------------------

MAIN_TEXT = (
    "📡 <b>LP Radar</b> — Polymarket liquidity-reward detector.\n\n"
    "I watch every market with an active LP reward pool and ping you when one "
    "matches your filters. Read-only — no wallet, no keys.\n\n"
    "Pick an option below 👇"
)

INVITE_ONLY_TEXT = (
    "🔒 <b>LP Radar is invite-only.</b>\n\n"
    "Enter your invite code:\n"
    "<code>/start YOUR_CODE</code>\n\n"
    "Don't have a code? This is a closed beta."
)

PRESETS_TEXT = (
    "⚡ <b>Presets</b> — one tap sets all your filters.\n\n"
    "🪙 <b>Low-bankroll</b> — minimal entry (≤50 sh), cheap outcomes (price ≤0.40), widest spread, no rating floor\n"
    "⚖️ <b>Balanced</b> — pool ≥$10, spread ≤4¢, min rating 🔵 B+\n"
    "🐳 <b>High-pool</b> — pool ≥$200/day, min rating 🟢 A+\n"
)

HELP_TEXT = (
    "❓ <b>LP Radar — guide</b>\n\n"

    "📡 <b>What it does</b>\n"
    "Polymarket rewards users who post limit orders near the midpoint of "
    "prediction markets. I scan every market with an active reward pool and "
    "rank the best opportunities for your budget. Read-only — no wallet, no keys.\n\n"

    "🚀 <b>Quick start</b>\n"
    "1️⃣ <b>/presets</b> — pick a profile that fits your budget\n"
    "2️⃣ <b>/scan</b> — see the top opportunities right now\n"
    "3️⃣ Tap 🔗 <b>Open market</b> to go place orders there\n"
    "4️⃣ Use 🔄 <b>Scan again</b> to refresh, 🎛 <b>Filters</b> to tune, "
    "🏠 <b>Menu</b> to navigate\n\n"

    "🃏 <b>How to read a result</b>\n"
    "<code>🔥 Rating 82 · S\n"
    "💰 $1,517/day pool — KOLESIE vs GenOne\n"
    "💵 price 0.500 · 📐 spread ≤2¢\n"
    "📦 min 250 sh · 👥 750 sh (live)\n"
    "🎮 Esports · ⏳ 3d</code>\n\n"
    "• <b>Rating</b> — quality score 0–100 (see below)\n"
    "• <b>$/day pool</b> — total daily prize shared among all LPs; "
    "your cut depends on how much you post\n"
    "• <b>price</b> — current outcome price (0–1)\n"
    "• <b>spread ≤N¢</b> — your orders must sit within N¢ of mid to qualify\n"
    "• <b>min N sh</b> — minimum order size to earn rewards\n"
    "• <b>👥 competition</b> — shares already resting in the reward zone "
    "(more = smaller cut for you). Three states:\n"
    "   <b>N sh (live)</b> — measured from the live orderbook\n"
    "   <b>low</b> — book checked, (almost) nothing in the zone\n"
    "   <b>n/a</b> — not measured yet (no live data) — rated cautiously\n"
    "• <b>⏳ / ♾</b> — time until market closes, or no end date\n\n"

    "⭐ <b>The Rating (0–100)</b>\n"
    "🔥 80+ <b>S</b> · 🟢 66+ <b>A</b> · 🔵 52+ <b>B</b> · 🟡 38+ <b>C</b> · ⚪ &lt;38 <b>D</b>\n\n"
    "Blends: ROI on posted capital (40%), pool size / prize (24%), your share "
    "of the pool vs competition (18%), spread width (9%), low entry cost (9%).\n"
    "Markets closing soon are penalised — a market closing in 2 hours scores "
    "near zero even with a large pool.\n\n"

    "🎛 <b>Filters</b> (/filters)\n"
    "• 💰 <b>Min pool</b> — skip markets with daily reward below this\n"
    "• 💵 <b>Price band</b> — only show markets in this outcome price range\n"
    "• ⭐ <b>Min rating</b> — hide markets below this quality tier (off = show all)\n"
    "• 🗓 <b>Term</b> — show only one duration band: "
    "&lt;6h · ≤3d · 3–14d · 2wk–2mo · &gt;2mo\n"
    "• 🏷 <b>Category</b> — show only one market type (Sports, Crypto, Politics…)\n"
    "• 🔢 <b>Top N</b> — how many results per scan (5 / 10 / 15 / 20)\n\n"

    "⚙️ <b>Advanced</b> (inside Filters — most can leave to presets)\n"
    "• 📐 <b>Max spread</b> — skip markets where qualifying requires tighter than N¢ from mid\n"
    "• 📦 <b>Max min-shares</b> — skip markets with a high minimum order size\n"
    "• ⏳ <b>Min close</b> — hide markets closing sooner than N hours (0 = off)\n\n"

    "🔔 <b>Alerts</b> (own section in the menu)\n"
    "Turn alerts on (🔔) and I keep <b>one self-updating board</b> of your top "
    "opportunities. Routine refreshes edit that same message in place — no "
    "spam, your menu stays put. When a genuinely new market shows up I re-post "
    "the board so it pings. Tune the pace with ⏱ <b>Alert every</b> "
    "(5m / 15m / 30m / 1h / 3h / 6h); /pause · /resume turn it off / on.\n\n"

    "💬 <b>Commands</b>\n"
    "/menu · /scan · /filters · /presets\n"
    "/set &lt;key&gt; &lt;value&gt; — set a filter manually "
    "(e.g. <code>/set top_n 10</code>, <code>/set min_hours_to_close 24</code>)\n"
    "/pause · /resume — mute / unmute alerts\n"
    "/help — this guide"
)

# Allowed values each filter steps through with the −/＋ buttons.
LADDERS: dict[str, list[float]] = {
    "min_lp_pool": [1, 5, 10, 25, 50, 100, 200, 500, 1000],
    "max_spread": [1, 2, 3, 4, 5],
    "max_min_shares": [50, 100, 250, 500, 1000, 2000, 5000],
    "min_price": [0.01, 0.05, 0.10, 0.15, 0.20, 0.30, 0.40, 0.50],
    "max_price": [0.50, 0.60, 0.70, 0.80, 0.85, 0.90, 0.95, 0.99],
    "min_rating": [0, 38, 52, 66, 80],
    "min_hours_to_close": [0, 2, 6, 12, 24, 48, 72, 168],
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


# --- formatting ---------------------------------------------------------

def _market_url(o: Opportunity) -> str:
    """Link to the Polymarket page for this market.

    Polymarket has no standalone URL for granular sub-markets (sport halves,
    map totals, exact score, …) — they live as tabs/rows inside the parent
    match-event page, and both the /rewards search and a direct market URL
    resolve there. So we link to the event page (the closest reachable target,
    and where you actually place the LP limit orders); the card already names
    the exact market so you open the matching tab.
    """
    if o.event_slug:
        return f"https://polymarket.com/event/{o.event_slug}/{o.slug}"
    return f"https://polymarket.com/market/{o.slug}"


def _fmt_ttc(hours: float | None) -> str:
    """Human-friendly time-to-close (e.g. '5h', '2d'); '' when unknown."""
    if hours is None:
        return ""
    if hours < 1:
        return "&lt;1h"  # HTML-escaped: cards render with parse_mode=HTML
    if hours < 48:
        return f"{hours:.0f}h"
    return f"{hours / 24:.0f}d"


def _opp_block(o: Opportunity, idx: int) -> str:
    """One opportunity as a compact HTML block with a single inline link.

    Used to pack the whole top-N into a single message (no per-card spam).
    """
    cat = f"{categories.emoji_for(o.category)} {o.category or 'Other'}"
    # Market titles are free text (may contain <, >, &) and the card renders
    # with parse_mode=HTML — escape so a stray '<' can't break Telegram parsing.
    head = (f"{o.tier_emoji} <b>{idx}. Rating {o.rating:g}</b> · {o.tier} — "
            f"{html.escape(o.question)}")
    stats = (f"💰 <b>${o.pool:,.0f}/day</b> · 💵 {o.price:.3f} · "
             f"📐 ≤{o.display_spread}¢ · 📦 min {o.min_size:.0f} · 👥 {o.display_competition} · {cat}")
    ttc = _fmt_ttc(o.hours_to_close)
    stats += f" · ⏳ {ttc}" if ttc else " · ♾ no end date"
    if o.slug:
        return f'{head}\n{stats}\n<a href="{_market_url(o)}">🔗 Open market</a>'
    return f"{head}\n{stats}"


def _opps_message(opps: list[Opportunity], header: str) -> str:
    """Pack a list of opportunities into one Telegram message body."""
    body = "\n\n".join(_opp_block(o, i) for i, o in enumerate(opps, 1))
    return f"{header}\n\n{body}"


def _min_close_label(f) -> str:
    return "off" if f.min_hours_to_close == 0 else f"≥{f.min_hours_to_close:g}h"


def _filters_text(f) -> str:
    """Summary for the (basic) filters screen. Advanced + Alerts live in their
    own sub-screens but are summarised here so the full state is visible."""
    cat = f"{categories.emoji_for(f.category)} {f.category}" if f.category else "All"
    term = config.term_label(f.term) if f.term else "Any"
    adv = (f"📐 ≤{f.max_spread:g}¢ · 📦 ≤{f.max_min_shares:g} sh · "
           f"⏳ {_min_close_label(f)}")
    return (
        "🎛 <b>Filters</b>\n\n"
        f"💰 Min pool: <b>${f.min_lp_pool:g}/day</b>\n"
        f"💵 Price band: <b>{f.min_price:g} – {f.max_price:g}</b>\n"
        f"⭐ Min rating: <b>{_rating_label(f.min_rating)}</b>\n"
        f"🗓 Term: <b>{term}</b>\n"
        f"🏷 Category: <b>{cat}</b>\n"
        f"🔢 Show top: <b>{f.top_n:g}</b>\n\n"
        f"⚙️ Advanced: {adv}\n"
        f"{'🔔' if f.enabled else '🔕'} Alerts: <b>{'ON' if f.enabled else 'OFF'}</b>"
        f" · every {_interval_label(f.alert_interval_sec)}\n\n"
        "Tap a row to adjust."
    )


def _advanced_text(f) -> str:
    return (
        "⚙️ <b>Advanced filters</b>\n\n"
        f"📐 Max spread: <b>≤{f.max_spread:g}¢</b>\n"
        "Only markets whose reward zone is at least this wide.\n\n"
        f"📦 Max min-shares: <b>≤{f.max_min_shares:g}</b>\n"
        "Cap the minimum order size needed to qualify.\n\n"
        f"⏳ Min time to close: <b>{_min_close_label(f)}</b>\n"
        "Skip markets closing sooner than this.\n\n"
        "Most users can leave these to presets. Tap −/＋ to adjust."
    )


def _price_text(f) -> str:
    return (
        "💵 <b>Price band</b>\n\n"
        "Show only markets whose outcome price sits between "
        f"<b>{f.min_price:g}</b> and <b>{f.max_price:g}</b>.\n\n"
        "Lower prices = cheaper entry. Tap −/＋ to adjust each bound."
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


# --- keyboards ----------------------------------------------------------

def _stepper_row(key: str, label: str) -> list[InlineKeyboardButton]:
    """A ➖ [label] ➕ row that adjusts filter ``key`` via the f: callback."""
    return [
        InlineKeyboardButton("➖", callback_data=f"f:{key}:-"),
        InlineKeyboardButton(label, callback_data="noop"),
        InlineKeyboardButton("➕", callback_data=f"f:{key}:+"),
    ]


def _main_menu_kb(f) -> InlineKeyboardMarkup:
    alerts = (f"{'🔔' if f.enabled else '🔕'} Alerts: "
              f"{'ON' if f.enabled else 'OFF'}")
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔍 Scan now", callback_data="act:scan")],
        [InlineKeyboardButton("🎛 Filters", callback_data="menu:filters"),
         InlineKeyboardButton("⚡ Presets", callback_data="menu:presets")],
        [InlineKeyboardButton(alerts, callback_data="menu:alerts")],
        [InlineKeyboardButton("❓ Help", callback_data="menu:help")],
    ])


def _filters_kb(f) -> InlineKeyboardMarkup:
    """Basic filters most users touch. Rarely-used knobs live in ⚙️ Advanced,
    and notification settings in 🔔 Alerts (own sub-screens)."""
    return InlineKeyboardMarkup([
        _stepper_row("min_lp_pool", f"💰 ${f.min_lp_pool:g}/day"),
        [InlineKeyboardButton(
            f"💵 Price: {f.min_price:g}–{f.max_price:g}", callback_data="menu:price")],
        _stepper_row("min_rating", f"⭐ Min rating: {_rating_label(f.min_rating)}"),
        [InlineKeyboardButton(
            f"🗓 Term: {config.term_label(f.term) if f.term else 'Any'}",
            callback_data="menu:term")],
        [InlineKeyboardButton(
            f"🏷 Category: {f.category or 'All'}", callback_data="menu:cat")],
        _stepper_row("top_n", f"🔢 Top: {f.top_n:g}"),
        [InlineKeyboardButton("⚙️ Advanced", callback_data="menu:advanced")],
        [InlineKeyboardButton("⚡ Presets", callback_data="menu:presets"),
         InlineKeyboardButton("🔍 Scan", callback_data="act:scan")],
        [InlineKeyboardButton("🏠 Menu", callback_data="menu:main")],
    ])


def _advanced_kb(f) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        _stepper_row("max_spread", f"📐 ≤{f.max_spread:g}¢"),
        _stepper_row("max_min_shares", f"📦 ≤{f.max_min_shares:g} sh"),
        _stepper_row("min_hours_to_close", f"⏳ Min close: {_min_close_label(f)}"),
        [InlineKeyboardButton("⬅️ Back to filters", callback_data="menu:filters")],
    ])


def _price_kb(f) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        _stepper_row("min_price", f"💵 Min price ≥{f.min_price:g}"),
        _stepper_row("max_price", f"💵 Max price ≤{f.max_price:g}"),
        [InlineKeyboardButton("⬅️ Back to filters", callback_data="menu:filters")],
    ])


def _alerts_kb(f) -> InlineKeyboardMarkup:
    toggle = "🔔 Alerts: ON" if f.enabled else "🔕 Alerts: OFF"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(toggle, callback_data="act:toggle:alerts")],
        _stepper_row("alert_interval_sec",
                     f"⏱ Alert every: {_interval_label(f.alert_interval_sec)}"),
        [InlineKeyboardButton("🏠 Menu", callback_data="menu:main")],
    ])


def _presets_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🪙 Low-bankroll", callback_data="p:low-bankroll")],
        [InlineKeyboardButton("⚖️ Balanced", callback_data="p:balanced")],
        [InlineKeyboardButton("🐳 High-pool", callback_data="p:high-pool")],
        [InlineKeyboardButton("🏠 Menu", callback_data="menu:main")],
    ])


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
        rows.append([
            InlineKeyboardButton(label(names[j]), callback_data=f"c:{j}")
            for j in range(i, min(i + 2, len(names)))
        ])
    rows.append([InlineKeyboardButton("⬅️ Back to filters", callback_data="menu:filters")])
    return InlineKeyboardMarkup(rows)


def _term_kb(f) -> InlineKeyboardMarkup:
    """Picker: 'Any' + each duration group, one per row. ✓ marks the active one."""
    rows: list[list[InlineKeyboardButton]] = [
        [InlineKeyboardButton(
            f"🌐 Any{' ✓' if not f.term else ''}", callback_data="t:any")]
    ]
    for key in config.TERM_ORDER:
        check = " ✓" if key == f.term else ""
        rows.append([InlineKeyboardButton(
            f"🗓 {config.term_label(key)}{check}", callback_data=f"t:{key}")])
    rows.append([InlineKeyboardButton("⬅️ Back to filters", callback_data="menu:filters")])
    return InlineKeyboardMarkup(rows)


def _back_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton("🏠 Menu", callback_data="menu:main")]]
    )


def _help_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔍 Scan now", callback_data="act:scan"),
         InlineKeyboardButton("⚡ Presets", callback_data="menu:presets")],
        [InlineKeyboardButton("🎛 Filters", callback_data="menu:filters"),
         InlineKeyboardButton("🏠 Menu", callback_data="menu:main")],
    ])


# --- access gate --------------------------------------------------------

async def _gate(update: Update) -> bool:
    """Return True if the user is allowed. Otherwise reply and return False."""
    if await db.is_user_allowed(update.effective_chat.id):
        return True
    if update.callback_query:
        await update.callback_query.answer(
            "🔒 Invite-only. Send /start <code>", show_alert=True)
    else:
        await update.effective_message.reply_text(
            INVITE_ONLY_TEXT, parse_mode=ParseMode.HTML)
    return False


# --- screen helpers (work for both fresh messages and callback edits) ---

async def _send_or_edit(update: Update, text: str, kb: InlineKeyboardMarkup) -> None:
    if update.callback_query is not None:
        try:
            await update.callback_query.edit_message_text(
                text, reply_markup=kb, parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                raise
    else:
        await update.effective_message.reply_text(
            text, reply_markup=kb, parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


async def _show_main(update: Update, f) -> None:
    await _send_or_edit(update, MAIN_TEXT, _main_menu_kb(f))


async def _show_filters(update: Update, f) -> None:
    await _send_or_edit(update, _filters_text(f), _filters_kb(f))


async def _show_advanced(update: Update, f) -> None:
    await _send_or_edit(update, _advanced_text(f), _advanced_kb(f))


async def _show_price(update: Update, f) -> None:
    await _send_or_edit(update, _price_text(f), _price_kb(f))


async def _show_alerts(update: Update, f) -> None:
    await _send_or_edit(update, _alerts_text(f), _alerts_kb(f))


# Which sub-screen each stepper key lives on, so an f: step re-renders the
# screen the user is actually on (not always the basic filters screen).
_FILTER_SCREEN = {
    "max_spread": "advanced", "max_min_shares": "advanced",
    "min_hours_to_close": "advanced",
    "min_price": "price", "max_price": "price",
    "alert_interval_sec": "alerts",
}


async def _show_filter_screen(update: Update, key: str, f) -> None:
    screen = _FILTER_SCREEN.get(key, "filters")
    if screen == "advanced":
        await _show_advanced(update, f)
    elif screen == "price":
        await _show_price(update, f)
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
        _category_kb(f))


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
        f"Current: <b>{cur}</b>",
        _term_kb(f))


async def _show_help(update: Update) -> None:
    await _send_or_edit(update, HELP_TEXT, _help_kb())


# --- scan (shared by command + callback) --------------------------------

# How many top-rated candidates to enrich+dedupe before picking the final
# top-N (a hot event spawns many sub-markets; we want distinct events). Scales
# with the user's top_n so a larger Top: N still yields N *distinct* events.
DEDUPE_HEAD = 25


def _enrich_head(top_n: int) -> int:
    return max(DEDUPE_HEAD, top_n * 2)


def _scan_actions_kb() -> InlineKeyboardMarkup:
    """Compact controls attached UNDER scan results so the panel is always
    reachable at the bottom — no scrolling back up after a scan."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🔄 Scan again", callback_data="act:rescan"),
        InlineKeyboardButton("🎛 Filters", callback_data="menu:filters"),
        InlineKeyboardButton("🏠 Menu", callback_data="menu:main"),
    ]])


# --- always-at-the-bottom controls --------------------------------------
#
# Telegram chats are strictly chronological — you cannot pin a message to the
# bottom. Two layers keep the panel reachable: (1) an inline action row under
# the alert board so the controls ride down with it on every re-post, and (2) a
# persistent reply bar docked above the text input that never scrolls away.

BTN_SCAN = "🔍 Scan"
BTN_FILTERS = "🎛 Filters"
BTN_MENU = "🏠 Menu"


def _reply_bar() -> ReplyKeyboardMarkup:
    """Persistent keyboard docked above the input — literally always at the
    bottom, regardless of any board re-post or scroll position."""
    return ReplyKeyboardMarkup(
        [[KeyboardButton(BTN_SCAN), KeyboardButton(BTN_FILTERS),
          KeyboardButton(BTN_MENU)]],
        resize_keyboard=True, is_persistent=True,
    )


def _board_actions_kb() -> InlineKeyboardMarkup:
    """Controls attached UNDER the alert board so they travel with it: when the
    board re-posts (a new opportunity) it lands at the bottom WITH these buttons.

    They open the panel as FRESH messages (board:* callbacks), not in-place edits
    — the board message id is owned by ``alert_job`` (it edits it on a quiet
    refresh, deletes it on a re-post), so editing it into a panel here would let
    the next re-post delete the user's panel mid-interaction."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(BTN_SCAN, callback_data="board:scan"),
        InlineKeyboardButton(BTN_FILTERS, callback_data="board:filters"),
        InlineKeyboardButton(BTN_MENU, callback_data="board:menu"),
    ]])


async def _safe_edit(message, text: str, kb: InlineKeyboardMarkup | None) -> None:
    try:
        await message.edit_text(
            text, reply_markup=kb, parse_mode=ParseMode.HTML,
            disable_web_page_preview=True)
    except BadRequest as e:
        if "not modified" not in str(e).lower():
            raise


async def _scan_into(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, message) -> None:
    """Run a fresh scan and render the result by editing *message* in place.

    Editing in place means re-scans (the 🔄 button) refresh the same top by
    our rating rather than spamming a new message each time.
    """
    f = await db.get_filters(chat_id)
    pm: Polymarket = ctx.application.bot_data["pm"]
    try:
        opps = await scan_fresh(pm, f)
    except Exception as e:  # noqa: BLE001
        log.exception("scan failed")
        await _safe_edit(message, f"Scan failed: {e}", _scan_actions_kb())
        return
    if not opps:
        await _safe_edit(
            message, "Nothing matches your filters right now. "
            "Try 🎛 Filters to loosen them.", _scan_actions_kb())
        return
    head = opps[:_enrich_head(f.top_n)]
    await enrich_events(pm, head)
    shown = dedupe_by_event(head)[:f.top_n]
    cat = (f"{categories.emoji_for(f.category)} {f.category}"
           if f.category else "All categories")
    header = f"🎯 <b>Top {len(shown)} LP opportunities</b> · {cat}"
    await _safe_edit(message, _opps_message(shown, header), _scan_actions_kb())


async def _do_scan(chat_id: int, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Fresh scan as a NEW message (typed /scan or the Scan button)."""
    msg = await ctx.bot.send_message(chat_id, "⏳ Scanning the LP sector…")
    await _scan_into(ctx, chat_id, msg)


# --- command handlers ---------------------------------------------------

async def _install_bar(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int) -> None:
    """(Re)assert the persistent reply bar. Telegram keeps it docked until
    removed, so this just guarantees it's present for this user."""
    await ctx.bot.send_message(
        chat_id,
        "⌨️ <i>Quick bar pinned below — Scan · Filters · Menu, one tap away.</i>",
        reply_markup=_reply_bar(), parse_mode=ParseMode.HTML)


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    code = ctx.args[0].strip() if ctx.args else ""

    if code:
        result = await db.use_invite_code(code, chat_id)
        if result == "ok":
            await db.upsert_user(chat_id)
            f = await db.get_filters(chat_id)
            await _install_bar(ctx, chat_id)
            await update.effective_message.reply_text(
                "✅ <b>Access granted!</b> Welcome to LP Radar.\n\n" + MAIN_TEXT,
                reply_markup=_main_menu_kb(f), parse_mode=ParseMode.HTML)
            return
        if result == "already_member":
            pass  # fall through to normal welcome below
        elif result == "invalid":
            await update.effective_message.reply_text(
                "❌ Invalid invite code. Check for typos and try again.")
            return
        elif result == "used":
            await update.effective_message.reply_text(
                "❌ This invite code has already been used.")
            return
        elif result == "full":
            await update.effective_message.reply_text(
                "❌ Beta is full — no spots left right now.")
            return

    if not await db.is_user_allowed(chat_id):
        await update.effective_message.reply_text(
            INVITE_ONLY_TEXT, parse_mode=ParseMode.HTML)
        return

    await db.upsert_user(chat_id)
    f = await db.get_filters(chat_id)
    await _install_bar(ctx, chat_id)
    await update.effective_message.reply_text(
        MAIN_TEXT, reply_markup=_main_menu_kb(f), parse_mode=ParseMode.HTML)


async def cmd_filters(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    f = await db.get_filters(chat_id)
    await update.effective_message.reply_text(
        _filters_text(f), reply_markup=_filters_kb(f), parse_mode=ParseMode.HTML)


async def cmd_presets(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    await update.effective_message.reply_text(
        PRESETS_TEXT, reply_markup=_presets_kb(), parse_mode=ParseMode.HTML)


async def cmd_set(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    if len(ctx.args) != 2:
        await update.message.reply_text(
            "Usage: /set <key> <value>\nKeys: " + ", ".join(LADDERS)
            + ", enabled, category, term\nTip: use /filters for tap-to-adjust.")
        return
    key, raw = ctx.args[0], ctx.args[1]
    if key == "term":
        want = raw.strip().lower()
        if want in ("any", "all", "none", ""):
            new_term = ""
        elif want in config.TERMS:
            new_term = want
        else:
            await update.message.reply_text(
                "Unknown term. Options: Any, " + ", ".join(config.TERM_ORDER))
            return
        await db.set_term(chat_id, new_term)
        await update.message.reply_text(
            f"✅ term = {config.term_label(new_term) if new_term else 'Any'}")
        return
    if key == "category":
        # accept "all"/"none"/"" to clear, or a (case-insensitive) category name
        want = raw.strip()
        if want.lower() in ("all", "none", ""):
            new_cat = ""
        else:
            match = next((n for n in categories.CATEGORY_NAMES
                          if n.lower() == want.lower()), None)
            if match is None:
                await update.message.reply_text(
                    "Unknown category. Options: All, "
                    + ", ".join(categories.CATEGORY_NAMES))
                return
            new_cat = match
        await db.set_category(chat_id, new_cat)
        await update.message.reply_text(f"✅ category = {new_cat or 'All'}")
        return
    try:
        value = float(raw)
    except ValueError:
        await update.message.reply_text("Value must be a number.")
        return
    try:
        await db.set_filter(chat_id, key, value)
    except ValueError:
        await update.message.reply_text(f"Unknown filter '{key}'.")
        return
    await update.message.reply_text(f"✅ {key} = {value:g}")


async def _toggle(update: Update, enabled: bool) -> None:
    if not await _gate(update):
        return
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    await db.set_filter(chat_id, "enabled", float(enabled))
    await update.message.reply_text("🔔 Alerts ON" if enabled else "🔕 Alerts OFF")


async def cmd_pause(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _toggle(update, False)


async def cmd_resume(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _toggle(update, True)


async def cmd_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    await _do_scan(chat_id, ctx)


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Route taps from the persistent reply bar (they arrive as plain text)."""
    if not update.message or not update.message.text:
        return
    text = update.message.text.strip()
    if text not in (BTN_SCAN, BTN_FILTERS, BTN_MENU):
        return  # not a bar button — ignore free-form text
    if not await _gate(update):
        return
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    if text == BTN_SCAN:
        await _do_scan(chat_id, ctx)
    elif text == BTN_FILTERS:
        f = await db.get_filters(chat_id)
        await update.message.reply_text(
            _filters_text(f), reply_markup=_filters_kb(f),
            parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    else:  # BTN_MENU
        f = await db.get_filters(chat_id)
        await update.message.reply_text(
            MAIN_TEXT, reply_markup=_main_menu_kb(f), parse_mode=ParseMode.HTML)


# --- admin commands -----------------------------------------------------

_ADMIN_DEL_KB = InlineKeyboardMarkup([[
    InlineKeyboardButton("🗑 Delete", callback_data="admin:del")
]])


def _gen_code() -> str:
    return secrets.token_hex(4).upper()  # e.g. "A3F7B29C"


async def cmd_admin(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    if not config.ADMIN_CHAT_ID or chat_id != config.ADMIN_CHAT_ID:
        return  # silently ignore for non-admins

    subcmd = ctx.args[0].lower() if ctx.args else ""

    if subcmd == "invite":
        n = 1
        if len(ctx.args) > 1:
            try:
                n = max(1, min(20, int(ctx.args[1])))
            except ValueError:
                await update.message.reply_text("Usage: /admin invite [n]",
                                                reply_markup=_ADMIN_DEL_KB)
                return
        codes = [_gen_code() for _ in range(n)]
        await db.create_invite_codes(codes)
        total = await db.count_allowed_users()
        lines = "\n".join(f"<code>{c}</code>" for c in codes)
        await update.message.reply_text(
            f"✅ Generated {n} code(s) ({total}/{config.MAX_USERS} spots used):\n\n{lines}",
            parse_mode=ParseMode.HTML, reply_markup=_ADMIN_DEL_KB)
        return

    if subcmd == "revoke":
        if len(ctx.args) < 2:
            await update.message.reply_text("Usage: /admin revoke <code_or_chat_id>",
                                            reply_markup=_ADMIN_DEL_KB)
            return
        arg = ctx.args[1]
        try:
            # treat purely-numeric arg as chat_id
            cid = int(arg)
            removed = await db.revoke_by_chat_id(cid)
            msg = f"✅ Revoked access for {cid}." if removed else f"No access found for {cid}."
        except ValueError:
            uid = await db.revoke_by_code(arg.upper())
            if uid is None:
                msg = "Code not found."
            else:
                msg = f"✅ Revoked code <code>{arg.upper()}</code>" + (
                    f" (was used by {uid})." if uid else " (unused).")
        await update.message.reply_text(msg, parse_mode=ParseMode.HTML,
                                        reply_markup=_ADMIN_DEL_KB)
        return

    if subcmd == "users":
        total = await db.count_allowed_users()
        codes = await db.list_invite_codes()
        used = [(c, uid) for c, _, uid, _ in codes if uid]
        unused = [c for c, _, uid, _ in codes if not uid]
        lines = [f"👥 <b>{total}/{config.MAX_USERS}</b> spots used\n"]
        if used:
            lines.append("<b>Active users:</b>")
            lines += [f"  <code>{c}</code> → {uid}" for c, uid in used]
        if unused:
            lines.append(f"\n<b>Unused codes ({len(unused)}):</b>")
            lines += [f"  <code>{c}</code>" for c in unused]
        await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML,
                                        reply_markup=_ADMIN_DEL_KB)
        return

    await update.message.reply_text(
        "Admin commands:\n"
        "/admin invite [n] — generate n invite codes\n"
        "/admin revoke <code|chat_id> — revoke access\n"
        "/admin users — list users and codes",
        reply_markup=_ADMIN_DEL_KB)


# --- callback router ----------------------------------------------------

async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    q = update.callback_query
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    data = q.data or ""

    if data == "noop":
        await q.answer()
        return

    if data == "admin:del":
        await q.answer()
        if config.ADMIN_CHAT_ID and chat_id == config.ADMIN_CHAT_ID:
            try:
                await q.message.delete()
            except BadRequest:
                pass
        return

    if data == "menu:main":
        await q.answer()
        await _show_main(update, await db.get_filters(chat_id))
        return
    if data == "menu:filters":
        await q.answer()
        await _show_filters(update, await db.get_filters(chat_id))
        return
    if data == "menu:presets":
        await q.answer()
        await _show_presets(update)
        return
    if data == "menu:advanced":
        await q.answer()
        await _show_advanced(update, await db.get_filters(chat_id))
        return
    if data == "menu:price":
        await q.answer()
        await _show_price(update, await db.get_filters(chat_id))
        return
    if data == "menu:alerts":
        await q.answer()
        await _show_alerts(update, await db.get_filters(chat_id))
        return
    if data == "menu:cat":
        await q.answer()
        await _show_categories(update, await db.get_filters(chat_id))
        return
    if data == "menu:term":
        await q.answer()
        await _show_terms(update, await db.get_filters(chat_id))
        return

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
    if data == "menu:help":
        await q.answer()
        await _show_help(update)
        return

    # Board action row: open the panel as a FRESH message (never edit the board
    # itself — alert_job owns that message; see _board_actions_kb).
    if data == "board:scan":
        await q.answer("Scanning…")
        await _do_scan(chat_id, ctx)
        return
    if data == "board:filters":
        await q.answer()
        f = await db.get_filters(chat_id)
        await ctx.bot.send_message(
            chat_id, _filters_text(f), reply_markup=_filters_kb(f),
            parse_mode=ParseMode.HTML, disable_web_page_preview=True)
        return
    if data == "board:menu":
        await q.answer()
        f = await db.get_filters(chat_id)
        await ctx.bot.send_message(
            chat_id, MAIN_TEXT, reply_markup=_main_menu_kb(f),
            parse_mode=ParseMode.HTML)
        return

    if data == "act:scan":
        await q.answer("Scanning…")
        try:
            await q.edit_message_text("⏳ Scanning the LP sector…")
        except BadRequest:
            pass
        await _scan_into(ctx, chat_id, q.message)
        return

    if data == "act:rescan":
        await q.answer("Refreshing…")
        try:
            await q.edit_message_text("⏳ Refreshing the top…")
        except BadRequest:
            pass
        await _scan_into(ctx, chat_id, q.message)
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
            p = replace(PRESETS[name], enabled=cur.enabled, category=cur.category,
                        min_hours_to_close=cur.min_hours_to_close, term=cur.term,
                        top_n=cur.top_n)
            await db.set_filters(chat_id, p)
            await q.answer(f"Applied '{name}' ✅")
            await _show_filters(update, await db.get_filters(chat_id))
        else:
            await q.answer()
        return

    await q.answer()


# --- application wiring --------------------------------------------------

async def _post_init(app: Application) -> None:
    """Init DB inside PTB's own loop and publish the command menu.

    Doing DB init here (rather than asyncio.run() in main) avoids closing the
    event loop before run_polling() sets one up — which crashed on py3.12.
    """
    await db.init()
    await app.bot.set_my_commands([
        BotCommand("menu", "Open the main menu"),
        BotCommand("scan", "Top opportunities right now"),
        BotCommand("filters", "Adjust your filters"),
        BotCommand("presets", "Apply a preset"),
        BotCommand("pause", "Pause auto-alerts"),
        BotCommand("resume", "Resume auto-alerts"),
        BotCommand("help", "How it works"),
    ])
    log.info("DB initialised, commands published")


def _board_sig(opps: list[Opportunity]) -> str:
    """Stable signature of a board's content, so we can skip no-op edits.

    Keyed on each market and its pool bucket (whole dollars) — a pool nudge that
    wouldn't change the displayed figure shouldn't trigger an edit.
    """
    return "|".join(f"{o.condition_id}:{o.pool:.0f}" for o in opps)


async def _post_board(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int,
                      msg_id: int | None, body: str, *, repost: bool) -> int | None:
    """Render the board for a user and return its message id (None on Forbidden).

    repost=True  → a genuinely new opportunity: drop the old board and send a
                   fresh message so it pings and sits at the bottom of the chat.
    repost=False → a quiet refresh: edit the existing board in place (no new
                   message, no ping, panel stays put). Falls back to sending a
                   new message if the old one can't be edited (deleted by user).
    """
    kw = dict(parse_mode=ParseMode.HTML, disable_web_page_preview=True,
              reply_markup=_board_actions_kb())
    try:
        if not repost and msg_id is not None:
            try:
                await ctx.bot.edit_message_text(
                    body, chat_id=chat_id, message_id=msg_id, **kw)
                return msg_id
            except BadRequest as e:
                if "not modified" in str(e).lower():
                    return msg_id
                # Message gone / too old to edit — fall through to a fresh send.
        if repost and msg_id is not None:
            try:
                await ctx.bot.delete_message(chat_id, msg_id)
            except Exception:  # noqa: BLE001 - already gone; ignore
                pass
        sent = await ctx.bot.send_message(chat_id, body, **kw)
        return sent.message_id
    except Forbidden:
        # The user blocked (or deleted/deactivated) the bot. Auto-pause their
        # alerts so we stop trying every cycle and stop spamming tracebacks.
        # They drop out of enabled_users() next cycle; /resume re-enables them.
        await db.set_filter(chat_id, "enabled", 0.0)
        log.info("auto-paused alerts for %s (bot blocked by user)", chat_id)
        return None
    except Exception:  # noqa: BLE001
        log.exception("board post failed for %s", chat_id)
        return msg_id


async def alert_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Per-user digest: keep one self-updating board of the top opportunities.

    Ticks every ALERT_JOB_TICK_SEC but only acts for a user once their own
    ``alert_interval_sec`` has elapsed. Each user has a single board message:
    quiet refreshes edit it in place (no flood, panel stays put), and a
    genuinely new market re-posts it so it pings.
    """
    pm: Polymarket = ctx.application.bot_data["pm"]
    users = await db.enabled_users()
    if not users:
        return
    now = int(time.time())
    for chat_id in users:
        f = await db.get_filters(chat_id)
        if not f.enabled:
            continue
        msg_id, last_ts, last_sig = await db.get_alert_state(chat_id)
        if last_ts and now - last_ts < f.alert_interval_sec:
            continue  # not due yet for this user
        try:
            opps = await scan(pm, f)
        except Exception:  # noqa: BLE001
            log.exception("alert scan failed for %s", chat_id)
            continue
        head = opps[:_enrich_head(f.top_n)]
        await enrich_events(pm, head)
        # One row per event (best sub-market), capped — no per-event flood.
        board = dedupe_by_event(head)[:f.top_n]
        if not board:
            # Nothing matches right now; leave any existing board as-is and just
            # reset the timer so we re-check after the user's interval.
            await db.set_alert_state(chat_id, msg_id, now, last_sig)
            continue
        # A genuinely new (or pool-moved / cooldown-elapsed) market warrants a
        # real ping; a plain refresh of the same set does not.
        news = [o for o in board
                if await db.should_alert(chat_id, o.condition_id, o.pool)]
        sig = _board_sig(board)
        if news:
            for o in board:
                await db.mark_alerted(chat_id, o.condition_id, o.pool)
            body = _opps_message(board, "🚨 <b>New LP opportunities</b>")
            new_id = await _post_board(ctx, chat_id, msg_id, body, repost=True)
        elif sig != last_sig or msg_id is None:
            body = _opps_message(board, "📡 <b>LP board</b>")
            new_id = await _post_board(ctx, chat_id, msg_id, body, repost=False)
        else:
            new_id = msg_id  # unchanged — no edit needed
        await db.set_alert_state(chat_id, new_id, now, sig)


async def log_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Background rating instrumentation: snapshot the top markets-by-rating to
    scan_log so the formula's constants can later be tuned against real data.
    Never user-facing; uses a permissive filter to span the whole sector."""
    if not config.SCAN_LOG_ENABLED:
        return
    pm: Polymarket = ctx.application.bot_data["pm"]
    try:
        opps = await scan(pm, config.LOG_FILTERS)
    except Exception:  # noqa: BLE001
        log.exception("scan_log snapshot failed")
        return
    now = int(time.time())
    rows = [
        (now, o.condition_id, o.rating, o.pool, o.competition,
         o.est_daily, o.price, o.min_size, o.max_spread, o.hours_to_close)
        for o in opps[:config.LOG_TOP_N]
    ]
    try:
        await db.log_scan(rows)
        await db.purge_scan_log(config.LOG_RETENTION_DAYS)
    except Exception:  # noqa: BLE001
        log.exception("scan_log write failed")
        return
    log.info("scan_log: wrote %d rows", len(rows))


def build_application() -> Application:
    app = (
        Application.builder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .post_init(_post_init)
        .build()
    )
    app.bot_data["pm"] = Polymarket()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_start))
    app.add_handler(CommandHandler("help", _help_cmd))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("filters", cmd_filters))
    app.add_handler(CommandHandler("presets", cmd_presets))
    app.add_handler(CommandHandler("set", cmd_set))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(MessageHandler(tg_filters.TEXT & ~tg_filters.COMMAND, on_text))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.job_queue.run_repeating(alert_job, interval=config.ALERT_JOB_TICK_SEC, first=30)
    if config.SCAN_LOG_ENABLED:
        app.job_queue.run_repeating(log_job, interval=config.LOG_INTERVAL_SEC, first=60)
    return app


async def _help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    await db.upsert_user(update.effective_chat.id)
    await update.effective_message.reply_text(
        HELP_TEXT, reply_markup=_help_kb(), parse_mode=ParseMode.HTML)
