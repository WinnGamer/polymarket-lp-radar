"""Owner alert delivery, refresh and pause controls."""

from __future__ import annotations

import logging
import time

from telegram import (
    Update,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden
from telegram.ext import (
    ContextTypes,
)

from .. import config, db
from ..polymarket import Polymarket
from ..scanner import (
    Opportunity,
    dedupe_by_event,
    enrich_events,
    filter_opportunities,
    scan_rated,
)
from .access import _gate, _is_paid_owner
from .messages import _opps_message
from .scanner import _board_actions_kb, _enrich_head

log = logging.getLogger("lpradar.scanner")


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


def _board_sig(opps: list[Opportunity]) -> str:
    """Stable signature of a board's content, so we can skip no-op edits.

    Keyed on each market and its pool bucket (whole dollars) — a pool nudge that
    wouldn't change the displayed figure shouldn't trigger an edit.
    """
    return "|".join(f"{o.condition_id}:{o.pool:.0f}" for o in opps)


async def _post_board(
    ctx: ContextTypes.DEFAULT_TYPE,
    chat_id: int,
    msg_id: int | None,
    body: str,
    *,
    repost: bool,
    board: list[Opportunity] | None = None,
    filters=None,
) -> int | None:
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
        reply_markup=_board_actions_kb(board, paid_owner=_is_paid_owner(chat_id), filters=filters),
    )
    try:
        if not repost and msg_id is not None:
            try:
                await ctx.bot.edit_message_text(body, chat_id=chat_id, message_id=msg_id, **kw)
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
        await db.set_filter(chat_id, "enabled", 0.0)
        log.info("alerts_paused")
        return None
    except Exception:  # noqa: BLE001
        log.exception("board_post_failed")
        return msg_id


async def alert_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Only the configured owner can receive a board, even on a legacy DB."""
    chat_id = config.ADMIN_CHAT_ID
    if chat_id <= 0 or not await db.alerts_enabled(chat_id):
        return
    f = await db.get_filters(chat_id)
    msg_id, last_ts, last_sig = await db.get_alert_state(chat_id)
    now = int(time.time())
    if not f.enabled or (last_ts and now - last_ts < f.alert_interval_sec):
        return
    pm: Polymarket = ctx.application.bot_data["pm"]
    try:
        all_rated = await scan_rated(pm)
    except Exception:  # noqa: BLE001
        log.exception("board_scan_failed")
        return
    opps = filter_opportunities(all_rated, f)
    head = opps[: _enrich_head(f.top_n)]
    await enrich_events(pm, head)
    # One row per event (best sub-market), capped — no per-event flood.
    board = dedupe_by_event(head)[: f.top_n]
    log.info("board_refresh", extra={"count": len(board)})
    if not board:
        # Nothing matches right now; leave any existing board as-is and just
        # reset the timer so we re-check after the user's interval.
        await db.set_alert_state(chat_id, msg_id, now, last_sig)
        return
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
        new_id = await _post_board(ctx, chat_id, msg_id, body, repost=True, board=board, filters=f)
    elif sig != last_sig or msg_id is None:
        body = _opps_message(board, "📡 <b>LP board</b>")
        new_id = await _post_board(ctx, chat_id, msg_id, body, repost=False, board=board, filters=f)
    else:
        new_id = msg_id  # unchanged — no edit needed
    await db.set_alert_state(chat_id, new_id, now, sig)
