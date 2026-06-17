"""Telegram bot: interactive inline-keyboard UI + the periodic alert job.

UX overview
-----------
* /start, /menu        → main menu (inline buttons)
* 🎛 Filters           → adjust every filter with −/＋ steppers (no typing)
* ⚡ Presets           → one-tap preset application
* 🔔/🔕 Alerts         → toggle auto-alerts in place
* 🔍 Scan now          → top LP opportunities; edits the tracked panel in place
                         (each result block has a "🔗 Open market" link)
* All views share one "panel" message per user (tracked in bot_data); text
  commands reuse it so the chat never fills with stale control messages.
Slash commands (/set, /pause, /resume, /scan, /filters, /presets) still work
for power users.
"""
from __future__ import annotations
import html
import logging
from dataclasses import replace

from telegram import (
    BotCommand,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
)

from . import categories, config, db
from .config import PRESETS
from .polymarket import Polymarket
from .scanner import (Opportunity, dedupe_by_event, enrich_events, scan,
                      scan_fresh)

log = logging.getLogger("lpradar.bot")


# --- copy ---------------------------------------------------------------

MAIN_TEXT = (
    "📡 <b>LP Radar</b> — Polymarket liquidity-reward detector.\n\n"
    "I watch every market with an active LP reward pool and ping you when one "
    "matches your filters. Read-only — no wallet, no keys.\n\n"
    "Pick an option below 👇"
)

PRESETS_TEXT = (
    "⚡ <b>Presets</b> — one tap sets all your filters.\n\n"
    "🪙 <b>Low-bankroll</b> — cheap entry: price 0.05–0.20, max 100 sh, any pool.\n"
    "  Targets low-price markets where each share costs little — easy to meet the "
    "minimum order size with a small bankroll. Competition is usually thin here.\n\n"
    "⚖️ <b>Balanced</b> — sensible all-rounder: pool ≥$10, spread ≤4¢, price 0.10–0.90.\n"
    "  Filters out tiny pools and extreme prices, good starting point.\n\n"
    "🐳 <b>High-pool</b> — fat rewards only: pool ≥$200/day, max 2000 sh.\n"
    "  For users who can deploy meaningful capital and want maximum absolute earnings.\n"
)

HELP_TEXT = (
    "❓ <b>LP Radar — guide</b>\n\n"

    "📡 <b>What it does</b>\n"
    "Polymarket pays a daily reward to people who place limit orders near a "
    "market's mid-price (\"liquidity providers\"). I scan every market with a "
    "reward pool and surface the best ones for your bankroll. Read-only — no "
    "wallet, no keys.\n\n"

    "🚀 <b>Quick start</b>\n"
    "1️⃣ <b>/presets</b> — one tap sets sensible filters\n"
    "2️⃣ <b>/scan</b> — see the top opportunities right now\n"
    "3️⃣ Tap 🔗 <b>Open market</b> on a result to place orders there\n"
    "4️⃣ Under the results: 🔄 <b>Scan again</b> refreshes the list in place, "
    "🎛 <b>Filters</b> / 🏠 <b>Menu</b> are always one tap away\n\n"

    "🃏 <b>How to read a result</b>\n"
    "<code>🔥 1. Rating 82 · S — KOLESIE vs GenOne\n"
    "💰 $1,517/day · 💵 0.500 · 📐 ≤2¢ · 📦 min 250 · 👥 0 sh · 🎮 Esports · ⏳ 2d</code>\n"
    "🔗 <i>Open market</i>  ← link below each result\n\n"
    "• <b>#</b> — rank within the current top-N\n"
    "• <b>Rating · tier</b> — 0–100 quality score; tier = S/A/B/C/D (see below)\n"
    "• <b>market name</b> — the question / event title\n"
    "• <b>💰 $/day</b> — total daily reward pool, split among <i>all</i> LPs "
    "pro-rata; your cut depends on how much you post\n"
    "• <b>💵 price</b> — current first-outcome price (0–1)\n"
    "• <b>📐 ≤N¢</b> — orders must sit within N¢ of mid to score rewards\n"
    "• <b>📦 min N</b> — smallest qualifying order size (shares)\n"
    "• <b>👥 comp</b> — shares already resting in the zone; more = smaller cut\n"
    "• <b>⏳ / ♾</b> — time until the market closes, or no end date\n\n"

    "⭐ <b>The Rating (0–100)</b>\n"
    "🔥 80+ <b>S</b> · 🟢 66+ <b>A</b> · 🔵 52+ <b>B</b> · 🟡 38+ <b>C</b> · ⚪ &lt;38 <b>D</b>\n"
    "Higher = better risk/reward. It rewards: strong return on the capital you "
    "tie up, real $/day, low competition, a wide spread band, and a small entry.\n\n"

    "🎛 <b>Filters</b> (/filters)\n"
    "Tap −/＋ to tune each filter:\n"
    "• <b>💰 Min pool</b> — skip markets with a tiny reward\n"
    "• <b>📐 Max spread</b> — how tight your orders must be to qualify\n"
    "• <b>📦 Shares ≥ / ≤</b> — range for the market's min order size "
    "(≥ floor keeps out micro markets; ≤ ceiling limits capital needed)\n"
    "• <b>💵 Price ≥ / ≤</b> — outcome price band\n"
    "• <b>👥 Max competition</b> — skip crowded reward zones (0 = off)\n"
    "• <b>🗓 Term</b> — duration band (&lt;6h · ≤3d · 3–14d · 2wk–2mo · &gt;2mo)\n"
    "• <b>🏷 Category</b> — one market type or all\n"
    "• <b>🔢 Top</b> — how many results to show (5 / 10 / 15 / 20)\n"
    "/presets applies a full preset in one tap.\n\n"

    "💬 <b>Commands</b>\n"
    "/menu · /scan · /filters · /presets\n"
    "/set &lt;key&gt; &lt;value&gt; — set one filter manually "
    "(e.g. <code>/set top_n 10</code>, <code>/set term short</code>)\n"
    "/pause · /resume — mute / unmute alerts\n"
    "/help — this guide"
)

# Allowed values each filter steps through with the −/＋ buttons.
LADDERS: dict[str, list[float]] = {
    "min_lp_pool": [1, 5, 10, 25, 50, 100, 200, 500, 1000],
    "max_spread": [1, 2, 3, 4, 5],
    "min_min_shares": [0, 5, 10, 20, 50, 100, 250, 500],
    "max_min_shares": [50, 100, 250, 500, 1000, 2000, 5000],
    "min_price": [0.01, 0.05, 0.10, 0.15, 0.20, 0.30, 0.40, 0.50],
    "max_price": [0.50, 0.60, 0.70, 0.80, 0.85, 0.90, 0.95, 0.99],
    "max_competition": [0, 100, 250, 500, 1000, 2000, 5000],
    "top_n": [5, 10, 15, 20],
}


def _step_filter(key: str, cur: float, direction: int) -> float:
    """Return the next/previous ladder value relative to ``cur``."""
    ladder = LADDERS[key]
    if direction > 0:
        higher = [v for v in ladder if v > cur + 1e-9]
        return float(higher[0] if higher else ladder[-1])
    lower = [v for v in ladder if v < cur - 1e-9]
    return float(lower[-1] if lower else ladder[0])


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
        return "&lt;1h"
    if hours < 48:
        return f"{hours:.0f}h"
    return f"{hours / 24:.0f}d"


def _opp_block(o: Opportunity, idx: int) -> str:
    """One opportunity as a compact HTML block with a single inline link.

    Used to pack the whole top-N into a single message (no per-card spam).
    """
    comp = f"{o.competition:,.0f} sh" if o.competition is not None else "n/a"
    cat = f"{categories.emoji_for(o.category)} {o.category or 'Other'}"
    head = f"{o.tier_emoji} <b>{idx}. Rating {o.rating:g}</b> · {o.tier} — {html.escape(o.question)}"
    stats = (f"💰 <b>${o.pool:,.0f}/day</b> · 💵 {o.price:.3f} · "
             f"📐 ≤{html.escape(str(o.display_spread))}¢ · 📦 min {o.min_size:.0f} · 👥 {comp} · {cat}")
    ttc = _fmt_ttc(o.hours_to_close)
    stats += f" · ⏳ {ttc}" if ttc else " · ♾ no end date"
    if o.slug:
        return f'{head}\n{stats}\n<a href="{_market_url(o)}">🔗 Open market</a>'
    return f"{head}\n{stats}"


def _opps_message(opps: list[Opportunity], header: str) -> str:
    """Pack a list of opportunities into one Telegram message body."""
    body = "\n\n".join(_opp_block(o, i) for i, o in enumerate(opps, 1))
    return f"{header}\n\n{body}"


def _filters_text(f) -> str:
    comp = "off" if f.max_competition == 0 else f"≤{f.max_competition:g} sh"
    cat = f"{categories.emoji_for(f.category)} {f.category}" if f.category else "All"
    term = config.term_label(f.term) if f.term else "Any"
    return (
        "🎛 <b>Your filters</b>\n\n"
        f"💰 Min pool: <b>${f.min_lp_pool:g}/day</b>\n"
        f"📐 Max spread: <b>≤{f.max_spread:g}¢</b>\n"
        f"📦 Shares: <b>{f.min_min_shares:g} – {f.max_min_shares:g}</b>\n"
        f"💵 Price band: <b>{f.min_price:g} – {f.max_price:g}</b>\n"
        f"👥 Competition: <b>{comp}</b>\n"
        f"🗓 Term: <b>{term}</b>\n"
        f"🏷 Category: <b>{cat}</b>\n"
        f"🔢 Show top: <b>{f.top_n:g}</b>\n"
        f"{'🔔' if f.enabled else '🔕'} Alerts: <b>{'ON' if f.enabled else 'OFF'}</b>\n\n"
        "Tap −/＋ to adjust."
    )


# --- keyboards ----------------------------------------------------------

def _main_menu_kb(f) -> InlineKeyboardMarkup:
    toggle = "🔔 Alerts: ON" if f.enabled else "🔕 Alerts: OFF"
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🔍 Scan now", callback_data="act:scan")],
        [InlineKeyboardButton("🎛 Filters", callback_data="menu:filters"),
         InlineKeyboardButton("⚡ Presets", callback_data="menu:presets")],
        [InlineKeyboardButton(toggle, callback_data="act:toggle:main")],
        [InlineKeyboardButton("❓ Help", callback_data="menu:help")],
    ])


def _filters_kb(f) -> InlineKeyboardMarkup:
    def row(key: str, label: str) -> list[InlineKeyboardButton]:
        return [
            InlineKeyboardButton("➖", callback_data=f"f:{key}:-"),
            InlineKeyboardButton(label, callback_data="noop"),
            InlineKeyboardButton("➕", callback_data=f"f:{key}:+"),
        ]

    comp = "off" if f.max_competition == 0 else f"{f.max_competition:g}"
    toggle = "🔔 Alerts: ON" if f.enabled else "🔕 Alerts: OFF"
    return InlineKeyboardMarkup([
        row("min_lp_pool", f"💰 ${f.min_lp_pool:g}/day"),
        row("max_spread", f"📐 ≤{f.max_spread:g}¢"),
        row("min_min_shares", f"📦 sh ≥{f.min_min_shares:g}"),
        row("max_min_shares", f"📦 sh ≤{f.max_min_shares:g}"),
        row("min_price", f"💵 price ≥{f.min_price:g}"),
        row("max_price", f"💵 price ≤{f.max_price:g}"),
        row("max_competition", f"👥 comp ≤{comp}"),
        [InlineKeyboardButton(
            f"🗓 Term: {config.term_label(f.term) if f.term else 'Any'}",
            callback_data="menu:term")],
        [InlineKeyboardButton(
            f"🏷 Category: {f.category or 'All'}", callback_data="menu:cat")],
        row("top_n", f"🔢 Top: {f.top_n:g}"),
        [InlineKeyboardButton(toggle, callback_data="act:toggle:filters")],
        [InlineKeyboardButton("⚡ Presets", callback_data="menu:presets"),
         InlineKeyboardButton("🔍 Scan", callback_data="act:scan")],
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


# --- panel tracker (one active panel per user, reused across commands) ---
# Maps chat_id → message_id of the current panel message.
# Stored in bot_data so it resets on restart (acceptable: first command
# after restart will just send a new message and start tracking again).

def _get_panel_id(bot_data: dict, chat_id: int) -> int | None:
    return bot_data.get("panels", {}).get(chat_id)


def _set_panel_id(bot_data: dict, chat_id: int, msg_id: int) -> None:
    bot_data.setdefault("panels", {})[chat_id] = msg_id


async def _show_panel(
    update: Update | None,
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    text: str,
    kb: InlineKeyboardMarkup,
) -> None:
    """Show *text+kb* by editing the tracked panel message, or sending a new one.

    For callback queries the callback's own message is always the target (edits
    in-place) and becomes the new tracked panel. For text commands we reuse the
    previously tracked panel message so it never spawns a second panel.
    """
    kwargs = dict(reply_markup=kb, parse_mode=ParseMode.HTML,
                  disable_web_page_preview=True)

    if update is not None and update.callback_query is not None:
        try:
            await update.callback_query.edit_message_text(text, **kwargs)
        except BadRequest as e:
            if "not modified" not in str(e).lower():
                raise
        _set_panel_id(ctx.application.bot_data, chat_id,
                      update.callback_query.message.message_id)
        return

    # Text command path: try to reuse the tracked panel message.
    panel_id = _get_panel_id(ctx.application.bot_data, chat_id)
    if panel_id:
        try:
            await ctx.bot.edit_message_text(
                text, chat_id=chat_id, message_id=panel_id, **kwargs)
            return
        except BadRequest:
            pass  # Message deleted or too old → fall through

    # No panel yet (or stale): send a new message and start tracking.
    msg = await ctx.bot.send_message(chat_id, text, **kwargs)
    _set_panel_id(ctx.application.bot_data, chat_id, msg.message_id)


async def _show_main(update: Update, ctx: ContextTypes.DEFAULT_TYPE, f) -> None:
    await _show_panel(update, ctx, update.effective_chat.id, MAIN_TEXT, _main_menu_kb(f))


async def _show_filters(update: Update, ctx: ContextTypes.DEFAULT_TYPE, f) -> None:
    await _show_panel(update, ctx, update.effective_chat.id, _filters_text(f), _filters_kb(f))


async def _show_presets(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _show_panel(update, ctx, update.effective_chat.id, PRESETS_TEXT, _presets_kb())


async def _show_categories(update: Update, ctx: ContextTypes.DEFAULT_TYPE, f) -> None:
    cur = f.category or "All"
    await _show_panel(
        update, ctx, update.effective_chat.id,
        "🏷 <b>Category</b>\n\nShow only markets in one category, or "
        f"<b>All</b> for everything.\n\nCurrent: <b>{cur}</b>",
        _category_kb(f))


async def _show_terms(update: Update, ctx: ContextTypes.DEFAULT_TYPE, f) -> None:
    cur = config.term_label(f.term) if f.term else "Any"
    await _show_panel(
        update, ctx, update.effective_chat.id,
        "🗓 <b>Term</b>\n\nShow only markets in one duration band (by time "
        "until the market closes), or <b>Any</b> for all:\n\n"
        "• <b>Closing soon</b> — &lt;6h\n"
        "• <b>Short</b> — ≤3 days\n"
        "• <b>Medium</b> — 3–14 days\n"
        "• <b>Long</b> — 2 weeks–2 months\n"
        "• <b>Open-ended</b> — &gt;2 months / no end date\n\n"
        f"Current: <b>{cur}</b>",
        _term_kb(f))


async def _show_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _show_panel(update, ctx, update.effective_chat.id, HELP_TEXT, _help_kb())


# --- scan (shared by command + callback) --------------------------------

# How many top-rated candidates to enrich+dedupe before picking the final
# top-N. Hot events spawn ~3-5 sub-markets each, so we need ~5x the desired
# count to reliably yield top_n *distinct* events after deduplication.
DEDUPE_HEAD = 50


def _enrich_head(top_n: int) -> int:
    return max(DEDUPE_HEAD, top_n * 5)


def _scan_actions_kb() -> InlineKeyboardMarkup:
    """Compact controls attached UNDER scan results so the panel is always
    reachable at the bottom — no scrolling back up after a scan."""
    return InlineKeyboardMarkup([[
        InlineKeyboardButton("🔄 Scan again", callback_data="act:rescan"),
        InlineKeyboardButton("🎛 Filters", callback_data="menu:filters"),
        InlineKeyboardButton("🏠 Menu", callback_data="menu:main"),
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
    """Scan using the tracked panel message (reuse or create)."""
    panel_id = _get_panel_id(ctx.application.bot_data, chat_id)
    if panel_id:
        try:
            msg = await ctx.bot.edit_message_text(
                "⏳ Scanning the LP sector…", chat_id=chat_id, message_id=panel_id)
        except BadRequest:
            panel_id = None
    if not panel_id:
        msg = await ctx.bot.send_message(chat_id, "⏳ Scanning the LP sector…")
        _set_panel_id(ctx.application.bot_data, chat_id, msg.message_id)
    await _scan_into(ctx, chat_id, msg)


# --- command handlers ---------------------------------------------------

async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    f = await db.get_filters(chat_id)
    await _show_main(update, ctx, f)


async def cmd_filters(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    f = await db.get_filters(chat_id)
    await _show_filters(update, ctx, f)


async def cmd_presets(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    await _show_presets(update, ctx)


async def cmd_set(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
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
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    await db.set_filter(chat_id, "enabled", float(enabled))
    await update.message.reply_text("🔔 Alerts ON" if enabled else "🔕 Alerts OFF")


async def cmd_pause(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _toggle(update, False)


async def cmd_resume(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await _toggle(update, True)


async def cmd_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    await _do_scan(chat_id, ctx)


# --- callback router ----------------------------------------------------

async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    data = q.data or ""

    if data == "noop":
        await q.answer()
        return

    if data == "menu:main":
        await q.answer()
        await _show_main(update, ctx, await db.get_filters(chat_id))
        return
    if data == "menu:filters":
        await q.answer()
        await _show_filters(update, ctx, await db.get_filters(chat_id))
        return
    if data == "menu:presets":
        await q.answer()
        await _show_presets(update, ctx)
        return
    if data == "menu:cat":
        await q.answer()
        await _show_categories(update, ctx, await db.get_filters(chat_id))
        return
    if data == "menu:term":
        await q.answer()
        await _show_terms(update, ctx, await db.get_filters(chat_id))
        return

    if data.startswith("t:"):
        sel = data[2:]
        new_term = "" if sel == "any" else sel
        if new_term and new_term not in config.TERMS:
            await q.answer()
            return
        await db.set_term(chat_id, new_term)
        await q.answer(f"Term: {config.term_label(new_term) if new_term else 'Any'} ✅")
        await _show_terms(update, ctx, await db.get_filters(chat_id))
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
        await _show_categories(update, ctx, await db.get_filters(chat_id))
        return
    if data == "menu:help":
        await q.answer()
        await _show_help(update, ctx)
        return

    if data == "act:scan":
        await q.answer("Scanning…")
        # Register the callback message as the panel so _do_scan edits it.
        _set_panel_id(ctx.application.bot_data, chat_id, q.message.message_id)
        await _do_scan(chat_id, ctx)
        return

    if data == "act:rescan":
        await q.answer("Refreshing…")
        _set_panel_id(ctx.application.bot_data, chat_id, q.message.message_id)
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
        if origin == "filters":
            await _show_filters(update, ctx, f)
        else:
            await _show_main(update, ctx, f)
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
        # keep the shares band coherent
        if key == "min_min_shares" and newv >= f.max_min_shares:
            await q.answer("Min shares must stay below max")
            return
        if key == "max_min_shares" and newv <= f.min_min_shares:
            await q.answer("Max shares must stay above min")
            return
        await db.set_filter(chat_id, key, newv)
        await q.answer(f"{key} = {newv:g}")
        await _show_filters(update, ctx, await db.get_filters(chat_id))
        return

    if data.startswith("p:"):
        name = data[2:]
        if name in PRESETS:
            cur = await db.get_filters(chat_id)
            p = replace(PRESETS[name], enabled=cur.enabled, category=cur.category,
                        term=cur.term, top_n=cur.top_n)
            await db.set_filters(chat_id, p)
            await q.answer(f"Applied '{name}' ✅")
            await _show_filters(update, ctx, await db.get_filters(chat_id))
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


async def alert_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Periodic sweep: alert each enabled user about new fitting markets."""
    pm: Polymarket = ctx.application.bot_data["pm"]
    users = await db.enabled_users()
    if not users:
        return
    for chat_id in users:
        f = await db.get_filters(chat_id)
        if not f.enabled:
            continue
        try:
            opps = await scan(pm, f)
        except Exception:  # noqa: BLE001
            log.exception("alert scan failed for %s", chat_id)
            continue
        candidates: list[Opportunity] = []
        for o in opps[:_enrich_head(f.top_n)]:
            if await db.should_alert(chat_id, o.condition_id, o.pool):
                candidates.append(o)
        if not candidates:
            continue
        await enrich_events(pm, candidates)
        # One alert per event (best sub-market), capped — no per-event flood.
        fresh = dedupe_by_event(candidates)[:f.top_n]
        for o in fresh:
            await db.mark_alerted(chat_id, o.condition_id, o.pool)
        text = _opps_message(fresh, "🚨 <b>New LP opportunities</b>")
        kb = _scan_actions_kb()
        try:
            panel_id = _get_panel_id(ctx.application.bot_data, chat_id)
            if panel_id:
                try:
                    await ctx.bot.edit_message_text(
                        text, chat_id=chat_id, message_id=panel_id,
                        parse_mode=ParseMode.HTML, disable_web_page_preview=True,
                        reply_markup=kb)
                    continue
                except BadRequest:
                    pass
            msg = await ctx.bot.send_message(
                chat_id, text, parse_mode=ParseMode.HTML,
                disable_web_page_preview=True, reply_markup=kb)
            _set_panel_id(ctx.application.bot_data, chat_id, msg.message_id)
        except Exception:  # noqa: BLE001
            log.exception("alert send failed for %s", chat_id)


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
    app.add_handler(CommandHandler("filters", cmd_filters))
    app.add_handler(CommandHandler("presets", cmd_presets))
    app.add_handler(CommandHandler("set", cmd_set))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.add_handler(CallbackQueryHandler(on_callback))
    app.job_queue.run_repeating(alert_job, interval=config.SCAN_INTERVAL_SEC, first=30)
    return app


async def _help_cmd(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await db.upsert_user(update.effective_chat.id)
    await _show_help(update, ctx)
