"""English Telegram copy and market card formatting."""

from __future__ import annotations

import html

from .. import categories, config
from ..scanner import (
    Opportunity,
)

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


PRESETS_TEXT = (
    "⚡ <b>Presets</b> — one tap sets all your filters.\n\n"
    "🪙 <b>Low-bankroll</b> — minimal entry (≤50 sh), widest spread, no rating floor — includes the daily Up/Down markets\n"
    "⚖️ <b>Balanced</b> — pool ≥$10, spread ≤4¢, min rating 🔵 B+\n"
    "🐳 <b>High-pool</b> — pool ≥$200/day, min rating 🟢 A+\n"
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
    head = (
        f"{o.tier_emoji} <b>{idx}. Rating {o.rating:g}</b> · {o.tier} — {html.escape(o.question)}"
    )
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
        warn = (
            " ⚠️"
            if o.book_spread is not None and o.book_spread * 100.0 >= config.BOOK_SPREAD_WARN_CENTS
            else ""
        )
        spread_txt = f"📐 ≤{o.display_spread}¢ · ↔ book {spr}{warn}"
    elif o.book_state == "bid_only":
        spread_txt = f"📐 ≤{o.display_spread}¢ · ↔ bid-only"
    elif o.book_state == "ask_only":
        spread_txt = f"📐 ≤{o.display_spread}¢ · ↔ ask-only"
    elif o.book_state == "empty":
        spread_txt = f"📐 ≤{o.display_spread}¢ · ↔ book —"  # measured, no orders
    else:
        spread_txt = f"📐 ≤{o.display_spread}¢"  # book not fetched (n/a)
    stats = (
        f"💰 <b>${o.pool:,.0f}/day pool</b> · 🫰 ~{earn} · "
        f"💵 Yes {o.price * 100:.0f}¢ / No {(1 - o.price) * 100:.0f}¢ · "
        f"{spread_txt} · 📦 min {o.min_size:.0f} · 👥 {o.display_competition} · {cat}"
    )
    ttc = _fmt_ttc(o.hours_to_close)
    stats += f" · ⏳ {ttc}" if ttc else " · ♾ no end date"
    if o.slug:
        return f'{head}\n{stats}\n<a href="{_market_url(o)}">🔗 Open market</a>'
    return f"{head}\n{stats}"


def _opps_message(opps: list[Opportunity], header: str) -> str:
    """Pack a list of opportunities into one Telegram message body."""
    body = "\n\n".join(_opp_block(o, i) for i, o in enumerate(opps, 1))
    return f"{header}\n\n{body}"
