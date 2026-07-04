"""Telegram bot: interactive inline-keyboard UI + the periodic alert job.

UX overview
-----------
* /start, /menu        → main menu (inline buttons)
* 🎛 Filters           → one flat screen of −/＋ steppers (pool, payout, spread,
                         min-shares, price band, rating, top-N); only Term and
                         Category open a picker list. No typing.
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
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from . import categories, config, db
from .config import PRESETS
from .polymarket import Polymarket
from .scanner import (Opportunity, dedupe_by_event, enrich_events, rating_tier,
                      scan, scan_fresh, scan_rated, filter_opportunities)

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
    "🪙 <b>Low-bankroll</b> — minimal entry (≤50 sh), widest spread, no rating floor — includes the daily Up/Down markets\n"
    "⚖️ <b>Balanced</b> — pool ≥$10, spread ≤4¢, min rating 🔵 B+\n"
    "🐳 <b>High-pool</b> — pool ≥$200/day, min rating 🟢 A+\n"
)

# HELP exceeds Telegram's 4096-char single-message cap, so it's kept as two
# parts and sent as two messages (only the second carries the nav keyboard).
HELP_TEXT_1 = (
    "❓ <b>LP Radar — guide</b>  (1/2)\n\n"

    "📡 <b>What it does</b>\n"
    "Polymarket pays users who post limit orders near the midpoint of prediction "
    "markets. I scan every market with an active reward pool and rank the best "
    "opportunities for your budget. Read-only — no wallet, no keys.\n\n"

    "🧩 <b>How it works (in plain terms)</b>\n"
    "You're <b>not betting</b> on who wins — you act like a shopkeeper. You put "
    "up two orders near the market's middle price (one to buy, one to sell) and "
    "leave them sitting there. For keeping the market liquid, Polymarket pays a "
    "daily reward, <b>split among everyone</b> doing the same. I find where that "
    "reward is biggest for the least competition.\n"
    "⚠️ <b>The catch:</b> your resting orders can actually get filled, leaving "
    "you holding a position that can move against you. A reward pool is <b>not</b> "
    "guaranteed profit — start small until you get a feel for it.\n\n"

    "🚀 <b>Quick start</b>\n"
    "1️⃣ <b>/presets</b> — pick a profile that fits your budget\n"
    "2️⃣ <b>/scan</b> — see the top opportunities right now\n"
    "3️⃣ Tap 🔗 <b>Open market</b> and place your orders there\n"
    "4️⃣ 🔄 <b>Scan again</b> to refresh · 🎛 <b>Filters</b> to tune · "
    "🏠 <b>Menu</b> to navigate\n\n"

    "🃏 <b>How to read a card</b>\n"
    "<code>🔥 Rating 82 · S\n"
    "💰 $1,517/day pool · 🫰 ~$18/day you\n"
    "💵 Yes 50¢ / No 50¢ · 📐 ≤2¢ · ↔ book 3¢ · 📦 min 250 · 👥 Low\n"
    "🎮 Esports · ⏳ 3d</code>\n\n"
    "• <b>Rating / tier</b> — overall score 0–100 (S / A / B / C / D)\n"
    "• 💰 <b>pool/day</b> — total daily prize, split among all LPs in that market\n"
    "• 🫰 <b>~$/day you</b> — your realistic cut at the minimum order size, after "
    "sharing the pool with competitors. Shows <b>⚠️pays $0</b> when under $1/day "
    "— Polymarket pays nothing below that floor\n"
    "• 💵 <b>Yes / No price</b> — current outcome probabilities in cents (e.g. Yes 65¢ / No 35¢)\n"
    "• 📐 <b>≤N¢</b> — your order must sit within N cents of the middle price to qualify\n"
    "• ↔ <b>book N¢</b> — how far apart the best buy and sell prices are right "
    "now (the live market spread) — different from the reward zone above; shown "
    "when the book was measured\n"
    "• 📦 <b>min N</b> — minimum order size to earn rewards\n"
    "• 👥 <b>competition</b> — liquidity already resting in the reward zone. "
    "Less = bigger cut for you:\n"
    "   <b>None · Low · Mild · Medium · High · Intense</b> (measured from the "
    "live book; <b>None</b> = the zone is empty)\n"
    "   <b>n/a</b> — book not checked; rating is ~20% lower as a precaution\n"
    "• ⏳ / ♾ — time until the market closes, or no end date"
)

HELP_TEXT_2 = (
    "⭐ <b>The rating (0–100)</b>  (2/2)\n"
    "🔥 <b>S</b> 80+ · 🟢 <b>A</b> 66+ · 🔵 <b>B</b> 52+ · "
    "🟡 <b>C</b> 38+ · ⚪ <b>D</b> &lt;38\n\n"
    "Factors in: return on posted capital, pool size, your share vs competition, "
    "reward zone width, and entry cost.\n"
    "⚖️ <b>Coin-flip (≈50/50) markets are favoured</b> over extreme-priced ones "
    "— a cheap longshot or a near-certainty sits next to the 0/1 boundary where "
    "a resolution gap can wipe your position.\n"
    "⚠️ Markets closing soon are penalised — a 2-hour window leaves little time "
    "to accumulate rewards.\n"
    "⚠️ If your realistic cut is under <b>$1/day</b>, Polymarket pays $0 — "
    "the rating for those markets is crushed to zero regardless of pool size.\n\n"

    "🎛 <b>Filters</b> (/filters)\n"
    "• ⭐ <b>Min rating</b> — hide markets below this tier (off = show all)\n"
    "• 💰 <b>Min pool</b> — skip markets with a daily reward below this\n"
    "• 💵 <b>Min payout</b> — hide markets where your realistic cut is below "
    "$N/day (Polymarket pays nothing under $1/day)\n"
    "• 👥 <b>Max competition</b> — only show markets at or below a crowdedness "
    "level (None / Low / Mild / Medium / High). Markets whose book isn't "
    "measured (n/a) are hidden while this is on\n"
    "• 📐 <b>Max spread</b> — skip markets with a reward zone narrower than N¢\n"
    "• 📦 <b>Max min-shares</b> — skip markets with a high minimum order size\n"
    "• 💵 <b>Price band</b> — only show markets in this outcome price range\n"
    "• 🗓 <b>Term</b> — market duration "
    "(&lt;6h · ≤3d · 3–14d · 2wk–2mo · &gt;2mo), plus a <b>Min close</b> "
    "floor to drop markets closing too soon\n"
    "• 🏷 <b>Category</b> — one market type only (Sports, Crypto, Politics…)\n"
    "• 🔢 <b>Show top</b> — how many results to show (5 / 10 / 15 / 20)\n"
    "Presets set sensible defaults for all of these — most users can stick "
    "to them.\n\n"

    "🔔 <b>Alerts</b> (own section in the menu)\n"
    "Turn on 🔔 and I keep <b>one self-updating board</b> with your top markets. "
    "Quiet refreshes edit the same message in place — no spam, your menu stays "
    "put. A genuinely new market re-posts the board with a ping. "
    "Tap 🗑 <b>Delete</b> under the board to dismiss it — the next alert "
    "will appear fresh. Adjust the pace: 5m / 15m / 30m / 1h / 3h / 6h.\n\n"

    "💬 <b>Commands</b>\n"
    "/menu · /scan · /filters · /presets · /help\n"
    "/pause · /resume — mute / unmute alerts\n"
    "/set &lt;key&gt; &lt;value&gt; — set a filter manually "
    "(e.g. <code>/set top_n 10</code>, <code>/set min_expected_payout 2</code>)"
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
_COMP_FILTER_LABELS = {0: "off", 1: "None", 2: "Low", 3: "Mild",
                       4: "Medium", 5: "High"}


def _comp_filter_label(v: float) -> str:
    """Human label for the max_competition ceiling ('off' / 'None only' / '≤ Low' …)."""
    lvl = _COMP_FILTER_LABELS.get(int(v), "off")
    if lvl == "off":
        return "off"
    if lvl == "None":
        return "None only"   # ceiling of None = only empty-book markets
    return f"≤ {lvl}"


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
        return f"https://polymarket.com/event/{o.event_slug}?r=winngamerx"
    return f"https://polymarket.com/market/{o.slug}?r=winngamerx"


def _fmt_ttc(hours: float | None) -> str:
    """Human-friendly time-to-close (e.g. '5h', '2d'); '' when unknown."""
    if hours is None:
        return ""
    if hours < 1:
        return "&lt;1h"  # HTML-escaped: cards render with parse_mode=HTML
    if hours < 48:
        return f"{hours:.0f}h"
    return f"{hours / 24:.0f}d"


def _fmt_earn(est: float) -> str:
    """Compact dollar formatting for the realistic per-day earnings figure."""
    if est < 1:
        return f"${est:.2f}"
    if est < 10:
        return f"${est:.1f}"
    return f"${est:,.0f}"


def _fmt_book_spread(spread: float | None) -> str:
    """Live top-of-book spread in cents (e.g. '3¢' / '2.5¢'); '' when unknown.

    This is the ACTUAL market spread, distinct from the reward ``max_spread``
    (the eligible zone) — handy to eyeball how tight the market is before you
    click through and quote.
    """
    if spread is None:
        return ""
    return f"{spread * 100:g}¢"


def _opp_block(o: Opportunity, idx: int) -> str:
    """One opportunity as a compact HTML block with a single inline link.

    Used to pack the whole top-N into a single message (no per-card spam).
    """
    cat = f"{categories.emoji_for(o.category)} {o.category or 'Other'}"
    # Market titles are free text (may contain <, >, &) and the card renders
    # with parse_mode=HTML — escape so a stray '<' can't break Telegram parsing.
    head = (f"{o.tier_emoji} <b>{idx}. Rating {o.rating:g}</b> · {o.tier} — "
            f"{html.escape(o.question)}")
    # 💰 = total daily pool (the prize, split among ALL LPs); 🫰 = your realistic
    # cut at min size given competition. Flag when your cut is under the $1/day
    # floor (Polymarket pays $0 there) so a fat pool can't look better than it is.
    earn = _fmt_earn(o.est_daily)
    if o.est_daily < config.MIN_PAYOUT_PER_DAY:
        earn += "/day ⚠️pays $0"
    else:
        earn += "/day you"
    # 📐 = reward-eligible zone (max_spread); "book N¢" = the actual live spread
    # in the orderbook right now — distinct numbers, both useful before quoting.
    spr = _fmt_book_spread(o.book_spread)
    spread_txt = f"📐 ≤{o.display_spread}¢" + (f" · ↔ book {spr}" if spr else "")
    stats = (f"💰 <b>${o.pool:,.0f}/day pool</b> · 🫰 ~{earn} · "
             f"💵 Yes {o.price * 100:.0f}¢ / No {(1 - o.price) * 100:.0f}¢ · "
             f"{spread_txt} · 📦 min {o.min_size:.0f} · 👥 {o.display_competition} · {cat}")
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
    """One flat screen with every knob. Steppers inline; only Term and
    Category open a picker (they need a list that won't fit on a row)."""
    return InlineKeyboardMarkup([
        # Master filter first, then the two "money" knobs (pool + your cut).
        _stepper_row("min_rating", f"⭐ Min rating: {_rating_label(f.min_rating)}"),
        _stepper_row("min_lp_pool", f"💰 Min pool: ${f.min_lp_pool:g}/day"),
        _stepper_row("min_expected_payout", f"💵 Min payout: {_payout_label(f)}"),
        _stepper_row("max_competition", f"👥 Max competition: {_comp_filter_label(f.max_competition)}"),
        # Qualification mechanics: reward-zone width and capital to lock.
        _stepper_row("max_spread", f"📐 Max spread: ≤{f.max_spread:g}¢"),
        _stepper_row("max_min_shares", f"📦 Max min-shares: ≤{f.max_min_shares:g}"),
        # Price band — both bounds inline.
        _stepper_row("min_price", f"💵 Min price: ≥{f.min_price:g}"),
        _stepper_row("max_price", f"💵 Max price: ≤{f.max_price:g}"),
        # Classification pickers (open a sub-screen with a list).
        [InlineKeyboardButton(
            f"🗓 Term: {config.term_label(f.term) if f.term else 'Any'}",
            callback_data="menu:term")],
        [InlineKeyboardButton(
            f"🏷 Category: {f.category or 'All'}", callback_data="menu:cat")],
        # Top N controls the *display* (how many cards), not which markets
        # qualify — so it sits with the Scan action, away from the filters.
        _stepper_row("top_n", f"🔢 Show top: {f.top_n:g}"),
        [InlineKeyboardButton("⚡ Presets", callback_data="menu:presets"),
         InlineKeyboardButton("🔍 Scan", callback_data="act:scan")],
        [InlineKeyboardButton("🏠 Menu", callback_data="menu:main")],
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
    # The fine time floor lives with the coarse duration picker — both are the
    # "when does it close" axis, so they share one screen.
    rows.append(_stepper_row("min_hours_to_close", f"⏳ Min close: {_min_close_label(f)}"))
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
        f"Current: <b>{cur}</b>\n\n"
        f"⏳ <b>Min close: {_min_close_label(f)}</b> — also drop any market "
        "closing sooner than this, so you have time to accumulate rewards.",
        _term_kb(f))


async def _show_help(update: Update) -> None:
    """Send the guide as two messages (it's over Telegram's 4096-char cap).

    Only the second part carries the nav keyboard. From a callback we edit the
    tapped message into part 1, then post part 2 fresh below it.
    """
    kw = dict(parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    if update.callback_query is not None:
        try:
            await update.callback_query.edit_message_text(HELP_TEXT_1, **kw)
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                raise
    else:
        await update.effective_message.reply_text(HELP_TEXT_1, **kw)
    await update.effective_message.reply_text(
        HELP_TEXT_2, reply_markup=_help_kb(), **kw)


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


def _board_actions_kb() -> InlineKeyboardMarkup:
    """A single dismiss button under the alert board — lets the user clear a
    notification they're done with without cluttering it with a control panel
    (use /menu, /scan, /filters for controls)."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🗑 Delete", callback_data="board:del"),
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

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    code = ctx.args[0].strip() if ctx.args else ""

    if code:
        result = await db.use_invite_code(code, chat_id)
        if result == "ok":
            await db.upsert_user(chat_id)
            f = await db.get_filters(chat_id)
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

    _BROADCASTS: dict[str, str] = {
        "update": (
            "🔄 <b>Bot Update</b>\n\n"
            "A new version is live! To apply the update, please:\n\n"
            "1. Clear your chat history with the bot\n"
            "2. Send /start to relaunch"
        ),
    }

    if subcmd in ("preview", "broadcast"):
        key = ctx.args[1].lower() if len(ctx.args) > 1 else ""
        text = _BROADCASTS.get(key, "")
        if not text:
            keys = ", ".join(_BROADCASTS)
            await update.message.reply_text(
                f"Usage: /admin {subcmd} <key>\nAvailable: {keys}",
                reply_markup=_ADMIN_DEL_KB)
            return
        if subcmd == "preview":
            await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML)
        else:
            all_users = await db.list_invite_codes()
            all_chat_ids = {uid for _, _, uid, _ in all_users if uid}
            ok, fail = 0, 0
            for cid in all_chat_ids:
                try:
                    await ctx.bot.send_message(cid, text, parse_mode=ParseMode.HTML)
                    ok += 1
                except Exception:
                    fail += 1
            await update.message.reply_text(
                f"📢 Broadcast sent: {ok} ok, {fail} failed.",
                reply_markup=_ADMIN_DEL_KB)
        return

    await update.message.reply_text(
        "Admin commands:\n"
        "/admin invite [n] — generate n invite codes\n"
        "/admin revoke <code|chat_id> — revoke access\n"
        "/admin users — list users and codes\n"
        "/admin preview <key> — send broadcast preview to yourself\n"
        "/admin broadcast <key> — send message to all users\nKeys: update",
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

    # Dismiss button on the alert board: delete it and forget its id so the next
    # tick posts a fresh board instead of trying to edit a deleted message.
    if data == "board:del":
        await q.answer("Dismissed")
        try:
            await q.message.delete()
        except BadRequest:
            pass
        _, last_ts, last_sig = await db.get_alert_state(chat_id)
        await db.set_alert_state(chat_id, None, last_ts, last_sig)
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

    Ratings are computed once per tick (scan_rated) on the shared market cache;
    per-user work is only a cheap list filter + enrich on the small top-N head.
    """
    pm: Polymarket = ctx.application.bot_data["pm"]
    users = await db.enabled_users()
    if not users:
        return
    now = int(time.time())

    # Determine which users are actually due before paying for the rated scan.
    due: list[tuple[int, object, int, str | None]] = []  # (chat_id, f, msg_id, last_sig)
    for chat_id in users:
        f = await db.get_filters(chat_id)
        if not f.enabled:
            continue
        msg_id, last_ts, last_sig = await db.get_alert_state(chat_id)
        if last_ts and now - last_ts < f.alert_interval_sec:
            continue
        due.append((chat_id, f, msg_id, last_sig))

    if not due:
        return

    # Build (or reuse) the pre-rated opportunity list once for this tick.
    try:
        all_rated = await scan_rated(pm)
    except Exception:  # noqa: BLE001
        log.exception("alert_job: rated scan failed")
        return

    for chat_id, f, msg_id, last_sig in due:
        opps = filter_opportunities(all_rated, f)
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
        # real ping; a plain refresh of the same set does not. One batched
        # lookup for the whole board instead of a query per market.
        items = [(o.condition_id, o.pool) for o in board]
        news_ids = await db.should_alert_many(chat_id, items)
        news = [o for o in board if o.condition_id in news_ids]
        sig = _board_sig(board)
        if news:
            await db.mark_alerted_many(chat_id, items)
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
         o.est_daily, o.price, o.min_size, o.max_spread, o.hours_to_close,
         o.api_competition, o.remaining_reward)
        for o in opps[:config.LOG_TOP_N]
    ]
    try:
        await db.log_scan(rows)
        await db.purge_scan_log(config.LOG_RETENTION_DAYS)
    except Exception:  # noqa: BLE001
        log.exception("scan_log write failed")
        return
    log.info("scan_log: wrote %d rows", len(rows))


async def heartbeat_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Touch the liveness file so the Docker healthcheck can detect a hung loop.

    Runs on PTB's job queue, so if the event loop stalls the file stops being
    refreshed and the container is flagged unhealthy. No-op when
    HEARTBEAT_FILE is unset (local/dev/tests)."""
    path = config.HEARTBEAT_FILE
    if not path:
        return
    try:
        with open(path, "w") as fh:
            fh.write(str(int(time.time())))
    except OSError:
        log.warning("heartbeat write failed: %s", path)


def build_application() -> Application:
    app = (
        Application.builder()
        .token(config.TELEGRAM_BOT_TOKEN)
        # Process each update as its own task so interactive commands (/start,
        # button taps) are serviced immediately instead of queueing behind the
        # heavy per-cycle alert_job (which sweeps thousands of markets + books
        # for every user and otherwise monopolises the single event loop —
        # the cause of the ~15s panel lag when a /start lands mid-cycle).
        .concurrent_updates(True)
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
    app.add_handler(CallbackQueryHandler(on_callback))
    app.job_queue.run_repeating(alert_job, interval=config.ALERT_JOB_TICK_SEC, first=30)
    if config.SCAN_LOG_ENABLED:
        app.job_queue.run_repeating(log_job, interval=config.LOG_INTERVAL_SEC, first=60)
    if config.HEARTBEAT_FILE:
        app.job_queue.run_repeating(
            heartbeat_job, interval=config.HEARTBEAT_INTERVAL_SEC, first=5)
    return app


async def _help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    await db.upsert_user(update.effective_chat.id)
    await _show_help(update)
