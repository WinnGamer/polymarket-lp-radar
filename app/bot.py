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
Slash commands (/pause, /resume, /scan, /filters, /presets) still work
alongside the buttons.
"""
from __future__ import annotations

import asyncio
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
                      scan, scan_fresh, scan_rated, filter_opportunities,
                      RATING_FORMULA_VERSION, cache_ages)

log = logging.getLogger("lpradar.bot")


def _is_paid_owner(chat_id: int) -> bool:
    return bool(config.PHASE2_BOT_ENABLED and config.ADMIN_CHAT_ID
                and chat_id == config.ADMIN_CHAT_ID)


# --- copy ---------------------------------------------------------------

MAIN_TEXT = (
    "📡 <b>LP Radar</b> — Polymarket liquidity-reward detector.\n\n"
    "I watch every market with an active LP reward pool and ping you when one "
    "matches your filters. Read-only — no wallet, no keys.\n\n"
    "Pick an option below 👇"
)

OWNER_MAIN_TEXT = (
    "📡 <b>LP Radar</b> — your Polymarket LP workspace.\n\n"
    "Scan reward markets, tune the filters and receive alerts. When a market "
    "is worth farming, open <b>⚙️ Auto-farm</b>, confirm the plan, and the bot "
    "maintains it only while the safety and profitability checks pass.\n\n"
    "Use <b>📊 Farm stats</b> inside Auto-farm to view your current reward-pool "
    "share and confirmed daily earnings.\n\n"
    "Choose an action below 👇"
)


def _main_text(*, paid_owner: bool) -> str:
    """Show the private workspace copy only to the configured owner."""
    return OWNER_MAIN_TEXT if paid_owner else MAIN_TEXT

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

LEGACY_HELP_TEXT = (
    "❓ <b>LP Radar — guide</b>\n\n"

    "📡 <b>What it does</b>\n"
    "Polymarket pays users who post limit orders near the middle price. I scan "
    "every market with a reward pool and rank the best for your budget. "
    "Read-only — no wallet, no keys.\n\n"

    "🚀 <b>Quick start</b>\n"
    "1️⃣ <b>/presets</b> — pick a profile for your budget\n"
    "2️⃣ <b>/scan</b> — top opportunities right now\n"
    "3️⃣ Tap 🔗 <b>Open market</b> and place your orders\n"
    "4️⃣ 🔄 Scan again · 🎛 Filters · 🏠 Menu to navigate\n\n"

    "🃏 <b>Reading a card</b>\n"
    "<code>🔥 Rating 82 · S\n"
    "💰 $1,517/day pool · 🫰 ~$18/day you\n"
    "💵 Yes 50¢ / No 50¢ · 📐 ≤2¢ · ↔ book 3¢ · 📦 min 250 · 👥 Low\n"
    "🎮 Esports · ⏳ 3d</code>\n"
    "• <b>Rating</b> — overall 0–100 (S/A/B/C/D)\n"
    "• 💰 <b>pool/day</b> — daily prize, split among all LPs\n"
    "• 🫰 <b>~$/day you</b> — your realistic cut at min size; shows "
    "<b>⚠️pays $0</b> under $1/day (Polymarket's floor)\n"
    "• 💵 <b>Yes/No</b> — outcome prices in cents\n"
    "• 📐 <b>≤N¢</b> — your order must sit within N¢ of the middle price\n"
    "• ↔ <b>book N¢</b> — the live market spread (gap between best buy/sell), "
    "distinct from the reward zone. <b>⚠️</b> = spread abnormally wide — a "
    "dislocated / likely-already-resolved book, best avoided (the rating sinks "
    "it too). <b>bid-only / ask-only</b> = only that side has orders (thin, "
    "one-sided market — no real spread); <b>—</b> = book empty; no ↔ = not checked\n"
    "• 📦 <b>min N</b> — min order size to earn\n"
    "• 👥 <b>competition</b> — liquidity resting in the zone, less = bigger "
    "cut: None/Low/Mild/Medium/High/Intense; <b>n/a</b> = not checked (rated lower to be safe)\n"
    "• 🏷 <b>category</b> — market type (Sports, Crypto, Politics…)\n"
    "• ⏳ / ♾ — time to close, or no end date\n\n"

    "⭐ <b>The rating</b> — 🔥 S 80+ · 🟢 A 66+ · 🔵 B 52+ · 🟡 C 38+ · ⚪ D &lt;38\n"
    "Weighs ROI on capital, pool size, your share vs competition, zone width, "
    "entry cost, and a direct priority for a LOWER min-shares requirement. Plus:\n"
    "⚖️ ≈50/50 markets favoured over extremes (a longshot / near-certainty "
    "sits by the 0/1 edge where a resolution gap wipes your position).\n"
    "⚠️ Closing soon → penalised (little time to earn).\n"
    "⚠️ Cut under $1/day → pays $0, rating crushed to zero.\n"
    "⚠️ Trap markets sunk → an orderbook that already prices the outcome as "
    "decided (a wildly wide spread, or one side collapsed to the 0/1 edge), or "
    "an old market that's barely traded (brand-new markets get a grace period, "
    "so fresh low-competition pools still surface).\n\n"

    "🎛 <b>Filters</b> (/filters)\n"
    "• ⭐ <b>Min rating</b> — hide markets below a tier\n"
    "• 💰 <b>Min pool</b> — min daily reward\n"
    "• 💵 <b>Min payout</b> — min realistic cut $/day\n"
    "• 👥 <b>Max competition</b> — only markets at/below a crowdedness "
    "level (unmeasured n/a hidden while on)\n"
    "• 📐 <b>Max spread</b> — min reward-zone width\n"
    "• 📦 <b>Max min-shares</b> — cap the min order size\n"
    "• 💵 <b>Price band</b> — outcome price range\n"
    "• 🗓 <b>Term</b> — duration (&lt;6h · ≤3d · 3–14d · 2wk–2mo · &gt;2mo) "
    "+ a <b>Min close</b> floor\n"
    "• 🏷 <b>Category</b> — one market type (Sports, Crypto…)\n"
    "• 🔢 <b>Show top</b> — how many results (5/10/15/20)\n"
    "Presets set sensible defaults — most users can stick to them.\n\n"

    "🔔 <b>Alerts</b> (menu section)\n"
    "Turn on 🔔 for <b>one self-updating board</b> of your top markets: quiet "
    "refreshes edit it in place (no spam), a new market re-posts with a ping. "
    "🗑 <b>Delete</b> dismisses it. Pace: 5m / 15m / 30m / 1h / 3h / 6h.\n\n"

    "💬 <b>Commands</b>\n"
    "/menu · /scan · /filters · /presets · /help\n"
    "/pause · /resume — mute / unmute alerts"
)

_RUSSIAN_HELP_TEXT = (
    "❓ <b>LP Radar — рабочий гайд</b>\n\n"
    "<b>1. Найти рынок</b>\n"
    "Нажми <b>🔍 Scan now</b>. Бот покажет LP-рынки по твоим фильтрам. "
    "Для быстрого старта используй <b>⚡ Presets</b>, для точной настройки — "
    "<b>🎛 Filters</b>.\n\n"
    "<b>2. Прочитать карточку</b>\n"
    "• <b>Rating</b> — оценка 0–100: S 80+, A 66+, B 52+, C 38+.\n"
    "• <b>pool/day</b> — весь дневной пул; он делится между LP.\n"
    "• <b>~$/day you</b> — консервативная оценка твоей доли, не гарантия.\n"
    "• <b>min N</b> — минимум shares для участия.\n"
    "• <b>👥 competition</b> — меньше конкуренция, выше возможная доля.\n"
    "• <b>↔ book</b> — текущий спред стакана; ⚠️ или односторонний стакан — "
    "повод пропустить рынок.\n\n"
    "<b>3. Запустить автофарм</b>\n"
    "Открой <b>⚙️ Auto-farm</b>, выбери рынок из свежего Scan и подтверди план. "
    "Бот ставит две post-only заявки, поддерживает их и останавливает фарм после "
    "двух подряд проверок ниже заданной доходности, при ошибке или по кнопке Stop.\n\n"
    "<b>Важно:</b> во время автофарма не ставь ручные ордера на этом аккаунте. "
    "Heartbeat Polymarket действует на весь торговый аккаунт. Бот отменяет только "
    "свои записанные ордера, но истёкший heartbeat платформы может отменить все "
    "открытые ордера.\n\n"
    "<b>4. Проверить результат</b>\n"
    "В Auto-farm нажми <b>📊 Farm stats</b>: там текущий процент reward pool, "
    "его расчётный темп и подтверждённый доход Polymarket за UTC-день. Процент "
    "меняется в реальном времени; подтверждённый доход — не прогноз.\n\n"
    "<b>5. Алерты</b>\n"
    "В <b>🔔 Alerts</b> включи одну обновляемую доску рынков и выбери частоту. "
    "Обычные обновления редактируют одно сообщение без спама; новый подходящий "
    "рынок приходит отдельным уведомлением.\n\n"
    "<b>Что помнить</b>\n"
    "LP rewards ≠ гарантированная прибыль: возможны fills, adverse selection и "
    "изменение конкуренции. Проверяй цену, стакан и лимит капитала перед каждым "
    "подтверждением.\n\n"
    "<b>Команды:</b> /menu · /scan · /filters · /presets · /paid · /pause · /resume"
)

HELP_TEXT = (
    "❓ <b>LP Radar — practical guide</b>\n\n"
    "<b>1. Find a market</b>\n"
    "Tap <b>🔍 Scan now</b> to see LP-reward markets matching your filters. "
    "Use <b>⚡ Presets</b> for a quick starting point and <b>🎛 Filters</b> "
    "for precise selection.\n\n"
    "<b>2. Read a card</b>\n"
    "• <b>Rating</b> — 0–100 score: S 80+, A 66+, B 52+, C 38+.\n"
    "• <b>pool/day</b> — the total daily pool, shared by all LPs.\n"
    "• <b>~$/day you</b> — conservative estimate of your share, not a guarantee.\n"
    "• <b>min N</b> — minimum shares required to qualify.\n"
    "• <b>👥 competition</b> — less competition can mean a larger reward share.\n"
    "• <b>↔ book</b> — current orderbook spread; ⚠️ or a one-sided book is a "
    "reason to skip the market.\n\n"
    "<b>3. Start auto-farm</b>\n"
    "Open <b>⚙️ Auto-farm</b>, choose a market from a fresh Scan and confirm the "
    "plan. The bot posts two post-only orders, maintains them, and stops after "
    "two consecutive checks below the profitability floor, on an error, or when "
    "you press Stop. If a bot order fills and Polymarket confirms it, the bot "
    "cancels the other leg and posts a separate post-only sell at the exact fill "
    "price; it never automatically sells below that price.\n\n"
    "<b>Important:</b> do not place manual orders on this account while auto-farm "
    "is active. Polymarket's heartbeat applies to the whole trading account. The "
    "bot cancels only its recorded order IDs, but an expired platform heartbeat "
    "can cancel every open order.\n\n"
    "<b>4. Check results</b>\n"
    "In Auto-farm, tap <b>📊 Farm stats</b> for your current reward-pool share, "
    "implied pace, and Polymarket-confirmed UTC-day earnings. The share changes "
    "in real time; confirmed earnings are not a forecast.\n\n"
    "<b>5. Alerts</b>\n"
    "In <b>🔔 Alerts</b>, enable one self-updating opportunity board and choose "
    "its cadence. Routine updates edit the same message; a new matching market "
    "arrives as a separate alert.\n\n"
    "<b>Remember</b>\n"
    "LP rewards are not guaranteed profit: fills, adverse selection and changing "
    "competition remain possible. Check price, orderbook and capital limit before "
    "every confirmation.\n\n"
    "<b>Commands:</b> /menu · /scan · /filters · /presets · /paid · /pause · /resume"
)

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
        return f"https://polymarket.com/event/{o.event_slug}?via=winngamerx"
    return f"https://polymarket.com/market/{o.slug}?via=winngamerx"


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
    # A one-sided book has no two-sided spread, so we label which side is resting
    # (the other side has no demand/supply) instead of hiding the field.
    spr = _fmt_book_spread(o.book_spread)
    if spr:
        # Flag a grossly wide live spread — a dislocated book (often an
        # effectively-resolved market still open), which the rating also sinks.
        warn = (" ⚠️" if o.book_spread is not None
                and o.book_spread * 100.0 >= config.BOOK_SPREAD_WARN_CENTS else "")
        spread_txt = f"📐 ≤{o.display_spread}¢ · ↔ book {spr}{warn}"
    elif o.book_state == "bid_only":
        spread_txt = f"📐 ≤{o.display_spread}¢ · ↔ bid-only"
    elif o.book_state == "ask_only":
        spread_txt = f"📐 ≤{o.display_spread}¢ · ↔ ask-only"
    elif o.book_state == "empty":
        spread_txt = f"📐 ≤{o.display_spread}¢ · ↔ book —"   # measured, no orders
    else:
        spread_txt = f"📐 ≤{o.display_spread}¢"              # book not fetched (n/a)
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


def _main_menu_kb(f, *, paid_owner: bool = False) -> InlineKeyboardMarkup:
    alerts = (f"{'🔔' if f.enabled else '🔕'} Alerts: "
              f"{'ON' if f.enabled else 'OFF'}")
    rows = [
        [InlineKeyboardButton("🔍 Scan now", callback_data="act:scan")],
        [InlineKeyboardButton("🎛 Filters", callback_data="menu:filters"),
         InlineKeyboardButton("⚡ Presets", callback_data="menu:presets")],
        [InlineKeyboardButton(alerts, callback_data="menu:alerts")],
        [InlineKeyboardButton("❓ Help", callback_data="menu:help")],
    ]
    if paid_owner:
        rows.insert(-1, [InlineKeyboardButton(
            "⚙️ Auto-farm", callback_data="menu:paid")])
    return InlineKeyboardMarkup(rows)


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
    chat_id = update.effective_chat.id
    paid_owner = _is_paid_owner(chat_id)
    await _send_or_edit(
        update, _main_text(paid_owner=paid_owner),
        _main_menu_kb(f, paid_owner=paid_owner))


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
    # One message, edited in place from the panel — so leaving Help doesn't
    # strand a second page (HELP is kept trimmed under Telegram's 4096 cap).
    await _send_or_edit(update, HELP_TEXT, _help_kb())


# --- scan (shared by command + callback) --------------------------------

# How many top-rated candidates to enrich+dedupe before picking the final
# top-N (a hot event spawns many sub-markets; we want distinct events). Scales
# with the user's top_n so a larger Top: N still yields N *distinct* events.
DEDUPE_HEAD = 25


def _enrich_head(top_n: int) -> int:
    return max(DEDUPE_HEAD, top_n * 2)


def _farmable(o: Opportunity, filters) -> bool:
    """Owner farm gate: honour user filters plus non-negotiable safety limits."""
    from phase2.limits import MAX_FARM_CAPITAL_USD, MAX_FARM_SHARES

    # ``scan_fresh`` already applies these filters before it renders cards, but
    # repeat the complete pure check here. This keeps an old scan callback from
    # offering/starting a farm after the owner changes price, category, term,
    # competition, or any other discovery filter.
    if not filter_opportunities([o], filters):
        return False
    # A one-sided book cannot produce the required paired LP quote.  Do not
    # advertise Farm for a market the paper preflight is guaranteed to reject.
    if o.book_state in {"ask_only", "bid_only", "empty"}:
        return False

    # A YES+NO pair costs at most approximately ``min_size`` pUSD at quoted
    # prices below $1 combined.  Keep a separate server-owned capital ceiling;
    # the Telegram filter narrows discovery but can never widen this limit.
    max_size = min(float(filters.max_min_shares), MAX_FARM_SHARES)
    return (o.rating >= float(filters.min_rating)
            and o.est_daily >= max(config.MIN_PAYOUT_PER_DAY,
                                   float(filters.min_expected_payout))
            and 0 < o.min_size <= max_size
            and o.min_size <= MAX_FARM_CAPITAL_USD)


def _scan_actions_kb(opps: list[Opportunity] | None = None, *,
                     paid_owner: bool = False, filters=None) -> InlineKeyboardMarkup:
    """Compact controls attached UNDER scan results so the panel is always
    reachable at the bottom — no scrolling back up after a scan."""
    rows: list[list[InlineKeyboardButton]] = []
    if paid_owner and opps:
        buttons = [InlineKeyboardButton(
            f"Farm #{idx}", callback_data=f"paid:select:{idx}")
            for idx, opp in enumerate(opps, 1)
            if filters is not None and _farmable(opp, filters)]
        for offset in range(0, len(buttons), 3):
            rows.append(buttons[offset:offset + 3])
    rows.append([
        InlineKeyboardButton("🔄 Scan again", callback_data="act:rescan"),
        InlineKeyboardButton("🎛 Filters", callback_data="menu:filters"),
        InlineKeyboardButton("🏠 Menu", callback_data="menu:main"),
    ])
    return InlineKeyboardMarkup(rows)


def _board_actions_kb(opps: list[Opportunity] | None = None, *,
                      paid_owner: bool = False, filters=None) -> InlineKeyboardMarkup:
    """Keep alert boards minimal, with direct owner-only farm selection."""
    rows: list[list[InlineKeyboardButton]] = []
    if paid_owner and opps and filters is not None:
        buttons = [InlineKeyboardButton(
            f"Farm #{idx}", callback_data=f"paid:select:{idx}")
            for idx, opp in enumerate(opps, 1) if _farmable(opp, filters)]
        for offset in range(0, len(buttons), 3):
            rows.append(buttons[offset:offset + 3])
    rows.append([InlineKeyboardButton("🗑 Delete", callback_data="board:del")])
    return InlineKeyboardMarkup(rows)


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
    if _is_paid_owner(chat_id):
        ctx.application.bot_data.setdefault("phase2_candidates", {})[chat_id] = {
            str(idx): opp for idx, opp in enumerate(shown, 1)
        }
    cat = (f"{categories.emoji_for(f.category)} {f.category}"
           if f.category else "All categories")
    header = f"🎯 <b>Top {len(shown)} LP opportunities</b> · {cat}"
    await _safe_edit(
        message, _opps_message(shown, header),
        _scan_actions_kb(shown, paid_owner=_is_paid_owner(chat_id), filters=f))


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
                "✅ <b>Access granted!</b> Welcome to LP Radar.\n\n" +
                _main_text(paid_owner=_is_paid_owner(chat_id)),
                reply_markup=_main_menu_kb(
                    f, paid_owner=_is_paid_owner(chat_id)),
                parse_mode=ParseMode.HTML)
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
        _main_text(paid_owner=_is_paid_owner(chat_id)), reply_markup=_main_menu_kb(
            f, paid_owner=_is_paid_owner(chat_id)),
        parse_mode=ParseMode.HTML)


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


# --- owner-only hosted session signer ----------------------------------

def _paid_manager(ctx: ContextTypes.DEFAULT_TYPE):
    manager = ctx.application.bot_data.get("phase2_session_manager")
    if manager is None:
        from phase2.session_runtime import manager_from_env
        manager = manager_from_env(config.ADMIN_CHAT_ID)
        ctx.application.bot_data["phase2_session_manager"] = manager
    return manager


def _paid_kb(row: dict | None, *, confirm: str = "") -> InlineKeyboardMarkup:
    if confirm == "authorize":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "✅ Authorize signer", callback_data="paid:authorize:yes"),
             InlineKeyboardButton("Cancel", callback_data="menu:paid")],
        ])
    if confirm == "revoke":
        return InlineKeyboardMarkup([
            [InlineKeyboardButton(
                "🛑 Revoke signer", callback_data="paid:revoke:yes"),
             InlineKeyboardButton("Cancel", callback_data="menu:paid")],
        ])
    rows: list[list[InlineKeyboardButton]] = []
    if row is None or row.get("state") in {"REVOKED", "EXPIRED"}:
        rows.append([InlineKeyboardButton(
            "🔐 Generate new signer", callback_data="paid:generate")])
    else:
        rows.append([
            InlineKeyboardButton("1h", callback_data="paid:ttl:3600"),
            InlineKeyboardButton("6h", callback_data="paid:ttl:21600"),
            InlineKeyboardButton("24h", callback_data="paid:ttl:86400"),
        ])
        rows.append([
            InlineKeyboardButton("cap $30", callback_data="paid:cap:30"),
            InlineKeyboardButton("$50", callback_data="paid:cap:50"),
            InlineKeyboardButton("$100", callback_data="paid:cap:100"),
        ])
        if row.get("state") == "ACTIVE":
            rows.append([InlineKeyboardButton(
                "🔎 CLOB auth preflight", callback_data="paid:preflight")])
            rows.append([InlineKeyboardButton(
                "🛑 Revoke", callback_data="paid:revoke")])
    rows.append([
        InlineKeyboardButton("🔄 Refresh", callback_data="menu:paid"),
        InlineKeyboardButton("🏠 Menu", callback_data="menu:main"),
    ])
    return InlineKeyboardMarkup(rows)


async def _show_paid(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_paid_owner(update.effective_chat.id):
        return
    if update.callback_query is not None and update.callback_query.message is not None:
        ctx.application.bot_data["phase2_owner_panel"] = (
            update.effective_chat.id, update.callback_query.message.message_id)
    try:
        manager = _paid_manager(ctx)
        row = manager.store.get_session_signer(config.ADMIN_CHAT_ID)
        status = None
        if row is not None:
            status = await asyncio.to_thread(manager.status)
            row = manager.store.get_session_signer(config.ADMIN_CHAT_ID)
        if status is None:
            details = (
                "Session signer: <b>not created</b>\n"
                "Trading: <b>PAUSED</b>")
        else:
            expiry = (time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(
                status.authorized_until)) if status.authorized_until else "not authorized")
            details = (
                f"State: <b>{html.escape(status.state)}</b>\n"
                f"Signer: <code>{html.escape(status.signer_address)}</code>\n"
                f"Wallet: <code>{html.escape(status.wallet_address)}</code>\n"
                f"Balance: <b>{status.balance_usd:g} pUSD</b> · "
                f"cap <b>${status.max_balance_raw / 1_000_000:g}</b>\n"
                f"Authorization: <b>{expiry}</b>\n"
                f"Preflight: <b>{'READY' if status.trade_ready else html.escape(status.reason)}</b>\n"
                "Trading: <b>PAUSED</b>")
        text = (
            "⚙️ <b>Phase 2 · owner account</b>\n\n"
            "The bot farms only in the connected user's Deposit Wallet. "
            "While active, this hosted signer has temporary custodial control "
            "over that wallet's full balance.\n\n" + details +
            "\n\n🚧 Hosted authorization is currently <b>BLOCKED</b>: "
            "Polymarket's public Builder relayer does not allow the required "
            "Deposit Wallet self-call. Trading remains paused; no funds were moved.")
        await _send_or_edit(update, text, _paid_kb(row))
    except Exception as exc:  # noqa: BLE001 - owner gets a redacted setup failure
        log.exception("Phase 2 owner panel failed")
        await _send_or_edit(
            update,
            "⚙️ <b>Phase 2 is not ready</b>\n\n"
            f"{html.escape(str(exc))}\n\nTrading remains <b>PAUSED</b>.",
            _paid_kb(None))


def _farm_controller(ctx: ContextTypes.DEFAULT_TYPE):
    """Lazily construct the owner-only local-signer farm process controller."""
    controller = ctx.application.bot_data.get("phase2_farm_controller")
    if controller is not None:
        return controller
    from phase2.farm_process import FarmMetrics, OwnerFarmController

    async def metrics(condition_id: str) -> FarmMetrics:
        pm: Polymarket = ctx.application.bot_data["pm"]
        opportunities = await scan_rated(pm)
        current = next((item for item in opportunities
                        if item.condition_id == condition_id), None)
        if current is None:
            return FarmMetrics(False, 0, 0, "reward market is no longer active")
        eligible = (current.rating >= 52 and
                    current.est_daily >= config.MIN_PAYOUT_PER_DAY)
        return FarmMetrics(
            eligible, current.rating, current.est_daily,
            "market fell below the base LP safety floor" if not eligible else "")

    controller = OwnerFarmController(metrics)
    ctx.application.bot_data["phase2_farm_controller"] = controller
    return controller


def _reward_telemetry(ctx: ContextTypes.DEFAULT_TYPE):
    """Lazy, read-only reward client using the existing owner CLOB auth."""
    service = ctx.application.bot_data.get("phase2_reward_telemetry")
    if service is None:
        import argparse
        import os

        from phase2.owner_spike import OwnerSpikeConfig, _client
        from phase2.rewards import RewardTelemetryClient
        from phase2.store import Phase2Store

        store = Phase2Store(os.environ["PHASE2_DATABASE_URL"])
        store.create_schema()
        # Reward telemetry is read-only, but uses the same authenticated CLOB
        # client configuration as the owner quoter.  ``from_env`` also needs
        # the command-mode fields that are irrelevant to this request.
        spike_args = argparse.Namespace(
            mode="auth", token_id="", price=.01, size=1.0, neg_risk=False)
        service = RewardTelemetryClient(
            _client(OwnerSpikeConfig.from_env(spike_args)), store)
        ctx.application.bot_data["phase2_reward_telemetry"] = service
    return service


async def _build_farm_spec(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int,
                           opportunity: Opportunity):
    """Resolve live token routing and run a no-signing quote preflight."""
    from phase2.farm_process import FarmSpec

    filters = await db.get_filters(chat_id)
    if not _farmable(opportunity, filters):
        raise RuntimeError("market no longer meets your farm filters or safety cap")
    pm: Polymarket = ctx.application.bot_data["pm"]
    market = await pm.clob_market(opportunity.condition_id)
    if market.get("active") is not True or market.get("closed") is not False:
        raise RuntimeError("market is no longer active")
    if market.get("accepting_orders") is not True:
        raise RuntimeError("market is not accepting orders")
    tokens = {str(item.get("outcome", "")).upper(): str(item.get("token_id") or "")
              for item in (market.get("tokens") or [])}
    if not tokens.get("YES") or not tokens.get("NO"):
        raise RuntimeError("market does not expose a YES/NO token pair")
    rewards = market.get("rewards") or {}
    min_size = float(rewards.get("min_size") or opportunity.min_size)
    if min_size <= 0:
        raise RuntimeError("market has no valid reward minimum")
    spec = FarmSpec(
        opportunity.condition_id, tokens["YES"], tokens["NO"],
        opportunity.question, min_size, min_size,
        bool(market.get("neg_risk")),
        min_rating=float(filters.min_rating),
        min_expected_daily=max(
            config.MIN_PAYOUT_PER_DAY,
            float(filters.min_expected_payout)),
    )
    await _farm_controller(ctx).preflight(spec)
    return spec


async def _notify_farm_end(ctx: ContextTypes.DEFAULT_TYPE, controller,
                           condition_id: str) -> None:
    """Notify the owner when a farm stops by guard, failure, or operator."""
    try:
        status = await controller.wait()
        if status.condition_id != condition_id:
            return
        icon = "✅" if status.state == "PAUSED" else "❌"
        reason = status.reason or "ready"
        if reason == "PULL_BREAK_EVEN_EXIT_FILLED":
            outcome = ("A confirmed bot fill was sold with a post-only order at "
                       "the same fill price.")
        elif reason == "PULL_BREAK_EVEN_EXIT_TIMEOUT":
            outcome = ("A confirmed bot BUY filled. Its post-only SELL at the "
                       "same price did not fill within 10 minutes and was "
                       "cancelled. The remaining position needs your review.")
        elif reason.startswith("KILL_BREAK_EVEN_EXIT_"):
            outcome = ("A confirmed bot BUY filled, but its break-even SELL "
                       "could not be verified or posted. The remaining position "
                       "needs your review.")
        else:
            outcome = ""
        await ctx.bot.send_message(
            config.ADMIN_CHAT_ID,
            f"{icon} <b>Phase 2 farm stopped</b>\n\n"
            f"Market: <b>{html.escape(status.question)}</b>\n"
            f"State: <b>{html.escape(status.state)}</b>\n"
            f"Reason: <b>{html.escape(reason)}</b>\n"
            f"Last rating: <b>{status.rating:g}</b>\n"
            f"Last estimate: <b>${status.expected_daily:g}/day</b>"
            + (f"\n\n{html.escape(outcome)}" if outcome else ""),
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🗑 Delete", callback_data="phase2:del")
            ]]))
        panel = ctx.application.bot_data.get("phase2_owner_panel")
        if panel is not None:
            chat_id, message_id = panel
            if chat_id == config.ADMIN_CHAT_ID:
                try:
                    await ctx.bot.edit_message_text(
                        _owner_panel_text(status), chat_id=chat_id,
                        message_id=message_id, reply_markup=_paid_kb(status),
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True)
                except BadRequest as exc:
                    if "not modified" not in str(exc).lower():
                        log.info("owner farm panel was not editable: %s", exc)
    except Exception:  # noqa: BLE001
        log.exception("Phase 2 farm completion notification failed")


def _owner_panel_text(status) -> str:
    """Stable Phase 2 status body used for a direct panel refresh."""
    market = html.escape(status.question) if status.question else "not selected"
    return (
        "<b>Phase 2 · owner farm</b>\n\n"
        f"State: <b>{html.escape(status.state)}</b>\n"
        f"Market: <b>{market}</b>\n"
        f"Rating: <b>{status.rating:g}</b> · expected "
        f"<b>${status.expected_daily:g}/day</b>\n"
        f"Reason: <b>{html.escape(status.reason or 'ready')}</b>\n\n"
        "The farm has stopped when State is PAUSED or ERROR. Check the final "
        "message for any remaining filled position or break-even exit result.")


def _paid_kb(status=None, *, confirm: str = "", nonce: str = "") -> InlineKeyboardMarkup:
    """Current owner-farm controls (supersedes the blocked session UI)."""
    if confirm == "farm":
        return InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "✅ Start farming", callback_data=f"paid:farm:yes:{nonce}"),
            InlineKeyboardButton("Cancel", callback_data="menu:paid"),
        ]])
    if confirm == "stop":
        return InlineKeyboardMarkup([[
            InlineKeyboardButton(
                "🛑 Stop and cancel", callback_data="paid:stop:yes"),
            InlineKeyboardButton("Continue farming", callback_data="menu:paid"),
        ]])
    active = bool(status is not None and getattr(status, "active", False))
    rows = [[InlineKeyboardButton(
        "🛑 Stop farming" if active else "🔎 Find a market to farm",
        callback_data="paid:stop" if active else "act:scan")]]
    rows.append([
        InlineKeyboardButton("🔄 Refresh", callback_data="menu:paid"),
        InlineKeyboardButton("📊 Farm stats", callback_data="paid:stats"),
    ])
    rows.append([InlineKeyboardButton("🏠 Menu", callback_data="menu:main")])
    return InlineKeyboardMarkup(rows)


async def _show_farm_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    status = _farm_controller(ctx).status()
    if not status.condition_id:
        raise RuntimeError("start or select a farm first")
    await update.callback_query.answer("Reading Polymarket rewards…")
    telemetry = await asyncio.to_thread(_reward_telemetry(ctx).observe, status.condition_id)
    pm: Polymarket = ctx.application.bot_data["pm"]
    opps = await scan_rated(pm)
    current = next((o for o in opps if o.condition_id == status.condition_id), None)
    pace = None
    if current is not None and telemetry.earning_percentage is not None:
        pace = current.pool * telemetry.earning_percentage / 100.0
    percent = (f"{telemetry.earning_percentage:.4g}%"
               if telemetry.earning_percentage is not None else "not currently scoring")
    confirmed = (f"${telemetry.confirmed_earnings:.6g} pUSD"
                 if telemetry.confirmed_earnings is not None else "not yet reported")
    pace_text = f"${pace:.6g}/day" if pace is not None else "n/a"
    await _send_or_edit(
        update,
        "📊 <b>Phase 2 reward stats</b>\n\n"
        f"Market: <b>{html.escape(status.question)}</b>\n"
        f"Current share of pool: <b>{percent}</b>\n"
        f"Current implied pace: <b>{pace_text}</b>\n"
        f"Confirmed Polymarket earnings ({telemetry.reward_date} UTC): "
        f"<b>{confirmed}</b>\n\n"
        "Share is realtime and can move. Confirmed earnings are Polymarket's "
        "day-scoped reward record, not a prediction.",
        _paid_kb(status))


async def _collect_farm_reward_telemetry(ctx: ContextTypes.DEFAULT_TYPE,
                                         controller, condition_id: str) -> None:
    """Quiet calibration feed; reward telemetry can never affect trading."""
    try:
        while True:
            try:
                await asyncio.to_thread(_reward_telemetry(ctx).observe, condition_id)
            except Exception:
                # L2 reward data is informative, not a safety dependency.  The
                # quoter must never be stopped or delayed by a stats endpoint.
                log.info("Phase 2 reward telemetry unavailable", exc_info=True)
            if not controller.status().active:
                return
            try:
                await asyncio.wait_for(controller.wait(), timeout=300)
                # The child ended: take one final day-scoped observation.
                await asyncio.to_thread(_reward_telemetry(ctx).observe, condition_id)
                return
            except asyncio.TimeoutError:
                pass
    except Exception:
        log.exception("Phase 2 reward telemetry task failed")


def _phase2_store(ctx: ContextTypes.DEFAULT_TYPE):
    """Return the durable Phase 2 ledger without exposing signer material."""
    store = ctx.application.bot_data.get("phase2_store")
    if store is None:
        import os

        from phase2.store import Phase2Store

        store = Phase2Store(os.environ["PHASE2_DATABASE_URL"])
        store.create_schema()
        ctx.application.bot_data["phase2_store"] = store
    return store


async def _notify_farm_fills(ctx: ContextTypes.DEFAULT_TYPE, controller,
                             condition_id: str, question: str,
                             started_at: float) -> None:
    """Notify the owner once for every confirmed fill of the active farm.

    The child quoter writes its signed-order ledger before it trades.  This
    parent-side observer reads only confirmed ledger rows, so it neither places
    nor cancels orders and cannot mistake a pending fill for an execution.
    """
    seen: set[tuple[str, str]] = set()
    try:
        while True:
            rows = await asyncio.to_thread(
                _phase2_store(ctx).confirmed_fills_since, condition_id, started_at)
            for row in rows:
                key = (str(row["trade_id"]), str(row["order_id"]))
                if key in seen:
                    continue
                seen.add(key)
                side = str(row["side"]).upper()
                action = (
                    "Safety cleanup has started. The bot will attempt a post-only "
                    f"SELL at <b>${float(row['price']):g}</b> and will not sell below "
                    "this purchase price."
                    if side == "BUY" else
                    "This is a confirmed exit fill for a bot order."
                )
                await ctx.bot.send_message(
                    config.ADMIN_CHAT_ID,
                    "✅ <b>Phase 2 order filled</b>\n\n"
                    f"Market: <b>{html.escape(question)}</b>\n"
                    f"Fill: <b>{html.escape(side)} {float(row['size']):g} "
                    f"{html.escape(str(row['outcome']).upper())} @ "
                    f"${float(row['price']):g}</b>\n\n{action}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup([[
                        InlineKeyboardButton("🗑 Delete", callback_data="phase2:del")
                    ]]),
                )
            if not controller.status().active:
                return
            await asyncio.sleep(2)
    except Exception:
        # Notification outages must never affect the real-money quoter.
        log.exception("Phase 2 fill notification task failed")


async def _show_paid(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_paid_owner(update.effective_chat.id):
        return
    try:
        status = _farm_controller(ctx).status()
        market = html.escape(status.question) if status.question else "not selected"
        text = (
            "⚙️ <b>Phase 2 · owner farm</b>\n\n"
            f"State: <b>{html.escape(status.state)}</b>\n"
            f"Market: <b>{market}</b>\n"
            f"Rating: <b>{status.rating:g}</b> · expected "
            f"<b>${status.expected_daily:g}/day</b>\n"
            f"Reason: <b>{html.escape(status.reason or 'ready')}</b>\n\n"
            "The Helsinki server holds the owner-only local signer for bounded "
            "Polymarket LP orders. A farm starts only after confirming a market "
            "from Scan. The bot stops after two consecutive below-floor "
            "profitability checks and requests cancellation plus reconciliation. "
            "A confirmed fill gets a post-only break-even exit; it is never "
            "repriced below its fill price.")
        await _send_or_edit(update, text, _paid_kb(status))
    except Exception as exc:  # noqa: BLE001
        log.exception("Phase 2 owner panel failed")
        await _send_or_edit(
            update,
            "⚙️ <b>Phase 2 is not ready</b>\n\n"
            f"{html.escape(str(exc))}\n\nTrading remains <b>PAUSED</b>.",
            _paid_kb())


async def cmd_paid(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not _is_paid_owner(update.effective_chat.id):
        return
    await _show_paid(update, ctx)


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
        "phase2": (
            "⚠️ Доступ к боту временно ограничен в связи с подготовкой "
            "следующей фазы. О возобновлении доступа сообщу отдельно."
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
        "/admin broadcast <key> — send message to all users\n"
        "Keys: update, phase2",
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

    # Phase 2 status notifications are ephemeral.  They are sent only to the
    # configured owner, who may dismiss them without affecting farm state.
    if data == "phase2:del":
        await q.answer("Dismissed")
        if _is_paid_owner(chat_id):
            try:
                await q.message.delete()
            except BadRequest:
                pass
        return

    if data == "menu:paid":
        if not _is_paid_owner(chat_id):
            await q.answer()
            return
        await q.answer()
        await _show_paid(update, ctx)
        return

    # Current owner-farm callbacks. Consume every paid:* callback here
    # so stale buttons from the retired hosted-session experiment fail closed.
    if data.startswith("paid:"):
        if not _is_paid_owner(chat_id):
            await q.answer()
            return
        try:
            controller = _farm_controller(ctx)
            if data == "paid:stats":
                await _show_farm_stats(update, ctx)
                return
            if data.startswith("paid:select:"):
                index = data.rsplit(":", 1)[1]
                candidates = ctx.application.bot_data.get(
                    "phase2_candidates", {}).get(chat_id, {})
                opportunity = candidates.get(index)
                if opportunity is None:
                    raise RuntimeError("scan result expired; scan again")
                await q.answer("Running live paper preflight…")
                spec = await _build_farm_spec(ctx, chat_id, opportunity)
                nonce = secrets.token_hex(4)
                ctx.application.bot_data.setdefault(
                    "phase2_pending_farms", {})[nonce] = (chat_id, spec)
                await _send_or_edit(
                    update,
                    "⚠️ <b>Start real-money LP farming?</b>\n\n"
                    f"Market: <b>{html.escape(spec.question)}</b>\n"
                    f"Size: <b>{spec.size:g} shares per side</b>\n"
                    f"Capital cap: <b>${spec.max_capital_usd:g}</b>\n"
                    f"Stop floor: rating <b>{spec.min_rating:g}</b> or "
                    f"expected <b>${spec.min_expected_daily:g}/day</b>\n\n"
                    "The bot will place two post-only orders, maintain heartbeat, "
                    "reprice when required, and stop after two consecutive "
                    "below-floor checks. A confirmed fill gets a post-only sell "
                    "at its exact fill price; fills and losses are still possible.",
                    _paid_kb(confirm="farm", nonce=nonce))
                return
            if data.startswith("paid:farm:yes:"):
                nonce = data.rsplit(":", 1)[1]
                pending = ctx.application.bot_data.get(
                    "phase2_pending_farms", {}).pop(nonce, None)
                if pending is None or pending[0] != chat_id:
                    raise RuntimeError("farm confirmation expired")
                await q.answer("Starting guarded farm…")
                await q.edit_message_text(
                    "⏳ Starting safety channels and final profitability check…")
                farm_started_at = time.time()
                status = await controller.start(pending[1])
                ctx.application.create_task(
                    _collect_farm_reward_telemetry(ctx, controller, status.condition_id),
                    name="phase2-reward-telemetry")
                ctx.application.create_task(
                    _notify_farm_fills(
                        ctx, controller, status.condition_id,
                        pending[1].question, farm_started_at),
                    name="phase2-fill-notification")
                ctx.application.create_task(
                    _notify_farm_end(ctx, controller, status.condition_id),
                    name="phase2-farm-notification")
                await _show_paid(update, ctx)
                return
            if data == "paid:stop":
                await q.answer()
                await _send_or_edit(
                    update,
                    "🛑 <b>Stop farming?</b>\n\n"
                    "The bot will signal the quoter, cancel all registered orders, "
                    "reconcile orders/trades and return to PAUSED.",
                    _paid_kb(confirm="stop"))
                return
            if data == "paid:stop:yes":
                await q.answer("Stopping and reconciling…")
                await q.edit_message_text(
                    "⏳ Cancelling orders and reconciling CLOB state…")
                await controller.stop()
                await _show_paid(update, ctx)
                return
            await q.answer("This Phase 2 control has expired", show_alert=True)
            await _show_paid(update, ctx)
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("Phase 2 owner farm action failed")
            await q.answer("Phase 2 action failed", show_alert=True)
            await _send_or_edit(
                update,
                "❌ <b>Phase 2 action failed</b>\n\n"
                f"{html.escape(str(exc))}\n\nTrading remains fail-closed.",
                InlineKeyboardMarkup([[InlineKeyboardButton(
                    "Back", callback_data="menu:paid")]]))
            return

    if data.startswith("paid:"):
        if not _is_paid_owner(chat_id):
            await q.answer()
            return
        try:
            manager = _paid_manager(ctx)
            if data == "paid:generate":
                await q.answer("Generating encrypted signer…")
                await asyncio.to_thread(manager.generate)
                await _show_paid(update, ctx)
                return
            if data.startswith("paid:ttl:"):
                ttl = int(data.rsplit(":", 1)[1])
                row = manager.store.get_session_signer(chat_id)
                if row is None:
                    raise RuntimeError("generate a session signer first")
                manager.store.update_session_signer_policy(
                    chat_id, ttl_sec=ttl,
                    max_balance_raw=int(row["max_balance_raw"]))
                await q.answer(f"TTL: {ttl // 3600}h")
                await _show_paid(update, ctx)
                return
            if data.startswith("paid:cap:"):
                from phase2.session_signer import usd_to_raw
                cap = int(data.rsplit(":", 1)[1])
                row = manager.store.get_session_signer(chat_id)
                if row is None:
                    raise RuntimeError("generate a session signer first")
                manager.store.update_session_signer_policy(
                    chat_id, ttl_sec=int(row["ttl_sec"]),
                    max_balance_raw=usd_to_raw(cap))
                await q.answer(f"Custody cap: ${cap}")
                await _show_paid(update, ctx)
                return
            if data == "paid:authorize":
                await q.answer()
                row = manager.store.get_session_signer(chat_id)
                await _send_or_edit(
                    update,
                    "⚠️ <b>Authorize hosted signer?</b>\n\n"
                    "Until the selected TTL expires or you revoke it, the Helsinki "
                    "server can sign orders and wallet calls for the entire Deposit "
                    "Wallet balance. This does not start trading yet.",
                    _paid_kb(row, confirm="authorize"))
                return
            if data == "paid:authorize:yes":
                await q.answer("Authorizing on Polygon…")
                await q.edit_message_text(
                    "⏳ Submitting owner-signed session authorization…")
                await asyncio.to_thread(manager.authorize)
                await _show_paid(update, ctx)
                return
            if data == "paid:preflight":
                from phase2.session_runtime import clob_preflight_from_env
                result = await asyncio.to_thread(
                    clob_preflight_from_env, manager)
                await q.answer(
                    f"CLOB ready · {result.collateral_balance:g} pUSD",
                    show_alert=True)
                await _show_paid(update, ctx)
                return
            if data == "paid:revoke":
                await q.answer()
                row = manager.store.get_session_signer(chat_id)
                await _send_or_edit(
                    update,
                    "🛑 <b>Revoke hosted signer?</b>\n\n"
                    "The signer will stop being authorized. Trading remains paused.",
                    _paid_kb(row, confirm="revoke"))
                return
            if data == "paid:revoke:yes":
                await q.answer("Revoking on Polygon…")
                await q.edit_message_text(
                    "⏳ Submitting owner-signed session revocation…")
                await asyncio.to_thread(manager.revoke)
                await _show_paid(update, ctx)
                return
        except Exception as exc:  # noqa: BLE001 - all paid actions fail closed
            log.exception("Phase 2 owner action failed")
            await q.answer("Phase 2 action failed", show_alert=True)
            await _send_or_edit(
                update,
                "❌ <b>Phase 2 action failed</b>\n\n"
                f"{html.escape(str(exc))}\n\nTrading remains <b>PAUSED</b>.",
                InlineKeyboardMarkup([[InlineKeyboardButton(
                    "Back", callback_data="menu:paid")]]))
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
    commands = [
        BotCommand("menu", "Open the main menu"),
        BotCommand("scan", "Top opportunities right now"),
        BotCommand("filters", "Adjust your filters"),
        BotCommand("presets", "Apply a preset"),
        BotCommand("pause", "Pause auto-alerts"),
        BotCommand("resume", "Resume auto-alerts"),
        BotCommand("help", "How it works"),
    ]
    if config.PHASE2_BOT_ENABLED and config.ADMIN_CHAT_ID:
        commands.append(BotCommand("paid", "Owner Phase 2 controls"))
    await app.bot.set_my_commands(commands)
    log.info("DB initialised, commands published")
    # Ping the admin on startup. `restart: always` + the healthcheck bring the
    # bot back after a crash/hang, so an UNEXPECTED "online" ping is the signal
    # that it went down and recovered. Best-effort — never block startup on it.
    if config.ADMIN_CHAT_ID:
        try:
            await app.bot.send_message(
                config.ADMIN_CHAT_ID,
                f"🟢 <b>LP Radar online</b> — started {time.strftime('%H:%M:%S UTC', time.gmtime())}."
                " (An unexpected ping = it restarted after a crash/hang.)",
                parse_mode=ParseMode.HTML)
        except Exception:  # noqa: BLE001 — a failed ping must not stop the bot
            log.warning("admin startup ping failed", exc_info=True)


async def _post_shutdown(app: Application) -> None:
    """Stop an active farm through guarded cleanup before the bot exits."""
    controller = app.bot_data.get("phase2_farm_controller")
    if controller is not None and controller.status().active:
        try:
            await controller.stop("bot shutdown")
        except Exception:  # noqa: BLE001
            log.exception("Phase 2 shutdown cleanup failed")
    pm = app.bot_data.get("pm")
    if pm is not None:
        await pm.aclose()


def _board_sig(opps: list[Opportunity]) -> str:
    """Stable signature of a board's content, so we can skip no-op edits.

    Keyed on each market and its pool bucket (whole dollars) — a pool nudge that
    wouldn't change the displayed figure shouldn't trigger an edit.
    """
    return "|".join(f"{o.condition_id}:{o.pool:.0f}" for o in opps)


async def _post_board(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int,
                      msg_id: int | None, body: str, *, repost: bool,
                      board: list[Opportunity] | None = None, filters=None) -> int | None:
    """Render the board for a user and return its message id (None on Forbidden).

    repost=True  → a genuinely new opportunity: drop the old board and send a
                   fresh message so it pings and sits at the bottom of the chat.
    repost=False → a quiet refresh: edit the existing board in place (no new
                   message, no ping, panel stays put). Falls back to sending a
                   new message if the old one can't be edited (deleted by user).
    """
    kw = dict(
        parse_mode=ParseMode.HTML,
        disable_web_page_preview=True,
        reply_markup=_board_actions_kb(
            board, paid_owner=_is_paid_owner(chat_id), filters=filters),
    )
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
        if _is_paid_owner(chat_id):
            ctx.application.bot_data.setdefault("phase2_candidates", {})[chat_id] = {
                str(idx): opp for idx, opp in enumerate(board, 1)
            }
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
            new_id = await _post_board(
                ctx, chat_id, msg_id, body, repost=True, board=board, filters=f)
        elif sig != last_sig or msg_id is None:
            body = _opps_message(board, "📡 <b>LP board</b>")
            new_id = await _post_board(
                ctx, chat_id, msg_id, body, repost=False, board=board, filters=f)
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
    ages = cache_ages()
    rows = [
        (now, o.condition_id, o.rating, o.pool, o.competition,
         o.est_daily, o.price, o.min_size, o.max_spread, o.hours_to_close,
         o.api_competition, o.remaining_reward, o.volume_24hr,
         RATING_FORMULA_VERSION, o.book_spread, o.book_state,
         ages["market"], ages["book"])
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
        .post_shutdown(_post_shutdown)
        .build()
    )
    app.bot_data["pm"] = Polymarket()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_start))
    app.add_handler(CommandHandler("help", _help_cmd))
    app.add_handler(CommandHandler("admin", cmd_admin))
    app.add_handler(CommandHandler("paid", cmd_paid))
    app.add_handler(CommandHandler("filters", cmd_filters))
    app.add_handler(CommandHandler("presets", cmd_presets))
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
