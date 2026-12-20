"""Manual scans, market selections and board buttons."""

from __future__ import annotations

import logging

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    ContextTypes,
)

from .. import categories, config, db
from ..polymarket import Polymarket
from ..scanner import (
    Opportunity,
    dedupe_by_event,
    enrich_events,
    filter_opportunities,
    scan_fresh,
)
from .access import _gate, _is_paid_owner
from .messages import _opps_message

log = logging.getLogger("lpradar.scanner")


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
    # A YES+NO pair costs at most approximately ``min_size`` pUSD at quoted
    # prices below $1 combined.  Keep a separate server-owned capital ceiling;
    # the Telegram filter narrows discovery but can never widen this limit.
    max_size = min(float(filters.max_min_shares), MAX_FARM_SHARES)
    return (
        o.rating >= float(filters.min_rating)
        and o.est_daily >= max(config.MIN_PAYOUT_PER_DAY, float(filters.min_expected_payout))
        and 0 < o.min_size <= max_size
        and o.min_size <= MAX_FARM_CAPITAL_USD
    )


def _scan_actions_kb(
    opps: list[Opportunity] | None = None, *, paid_owner: bool = False, filters=None
) -> InlineKeyboardMarkup:
    """Compact controls attached UNDER scan results so the panel is always
    reachable at the bottom — no scrolling back up after a scan."""
    rows: list[list[InlineKeyboardButton]] = []
    if paid_owner and opps:
        buttons = [
            InlineKeyboardButton(f"Farm #{idx}", callback_data=f"paid:select:{idx}")
            for idx, opp in enumerate(opps, 1)
            if filters is not None and _farmable(opp, filters)
        ]
        for offset in range(0, len(buttons), 3):
            rows.append(buttons[offset : offset + 3])
    rows.append(
        [
            InlineKeyboardButton("🔄 Scan again", callback_data="act:rescan"),
            InlineKeyboardButton("🎛 Filters", callback_data="menu:filters"),
            InlineKeyboardButton("🏠 Menu", callback_data="menu:main"),
        ]
    )
    return InlineKeyboardMarkup(rows)


def _board_actions_kb(
    opps: list[Opportunity] | None = None, *, paid_owner: bool = False, filters=None
) -> InlineKeyboardMarkup:
    """Keep alert boards minimal, with direct owner-only farm selection."""
    rows: list[list[InlineKeyboardButton]] = []
    if paid_owner and opps and filters is not None:
        buttons = [
            InlineKeyboardButton(f"Farm #{idx}", callback_data=f"paid:select:{idx}")
            for idx, opp in enumerate(opps, 1)
            if _farmable(opp, filters)
        ]
        for offset in range(0, len(buttons), 3):
            rows.append(buttons[offset : offset + 3])
    rows.append([InlineKeyboardButton("🗑 Delete", callback_data="board:del")])
    return InlineKeyboardMarkup(rows)


async def _safe_edit(message, text: str, kb: InlineKeyboardMarkup | None) -> None:
    try:
        await message.edit_text(
            text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True
        )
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
        log.info("manual_scan", extra={"count": len(opps)})
    except Exception:  # noqa: BLE001
        log.exception("scan_failed")
        await _safe_edit(message, "Scan failed. Try again.", _scan_actions_kb())
        return
    if not opps:
        await _safe_edit(
            message,
            "Nothing matches your filters right now. Try 🎛 Filters to loosen them.",
            _scan_actions_kb(),
        )
        return
    head = opps[: _enrich_head(f.top_n)]
    await enrich_events(pm, head)
    shown = dedupe_by_event(head)[: f.top_n]
    if _is_paid_owner(chat_id):
        ctx.application.bot_data.setdefault("phase2_candidates", {})[chat_id] = {
            str(idx): opp for idx, opp in enumerate(shown, 1)
        }
    cat = f"{categories.emoji_for(f.category)} {f.category}" if f.category else "All categories"
    header = f"🎯 <b>Top {len(shown)} LP opportunities</b> · {cat}"
    await _safe_edit(
        message,
        _opps_message(shown, header),
        _scan_actions_kb(shown, paid_owner=_is_paid_owner(chat_id), filters=f),
    )


async def _do_scan(chat_id: int, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Fresh scan as a NEW message (typed /scan or the Scan button)."""
    msg = await ctx.bot.send_message(chat_id, "⏳ Scanning the LP sector…")
    await _scan_into(ctx, chat_id, msg)


async def cmd_scan(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update):
        return
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    await _do_scan(chat_id, ctx)
