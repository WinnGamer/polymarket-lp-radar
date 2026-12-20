"""Farm telemetry and owner notifications."""

from __future__ import annotations

import asyncio
import html
import logging

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    ContextTypes,
)

from .. import config
from .keyboards import _owner_panel_text, _paid_kb
from .services import _phase2_store, _reward_telemetry

log = logging.getLogger("lpradar.trading")


async def _notify_farm_end(ctx: ContextTypes.DEFAULT_TYPE, controller, condition_id: str) -> None:
    """Notify the owner when a farm stops by guard, failure, or operator."""
    try:
        status = await controller.wait()
        if status.condition_id != condition_id:
            return
        icon = "✅" if status.state == "PAUSED" else "❌"
        reason = status.reason or "ready"
        if reason == "PULL_BREAK_EVEN_EXIT_FILLED":
            outcome = "A confirmed bot fill was sold with a post-only order at the same fill price."
        elif reason == "PULL_BREAK_EVEN_EXIT_TIMEOUT":
            outcome = (
                "A confirmed bot BUY filled. Its post-only SELL at the "
                "same price did not fill within 10 minutes and was "
                "cancelled. The remaining position needs your review."
            )
        elif reason.startswith("KILL_BREAK_EVEN_EXIT_"):
            outcome = (
                "A confirmed bot BUY filled, but its break-even SELL "
                "could not be verified or posted. The remaining position "
                "needs your review."
            )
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
            reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("🗑 Delete", callback_data="phase2:del")]]
            ),
        )
        panel = ctx.application.bot_data.get("phase2_owner_panel")
        if panel is not None:
            chat_id, message_id = panel
            if chat_id == config.ADMIN_CHAT_ID:
                try:
                    await ctx.bot.edit_message_text(
                        _owner_panel_text(status),
                        chat_id=chat_id,
                        message_id=message_id,
                        reply_markup=_paid_kb(status),
                        parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                except BadRequest as exc:
                    if "not modified" not in str(exc).lower():
                        log.info("panel_edit_failed")
    except Exception:  # noqa: BLE001
        log.exception("farm_notification_failed")


async def _collect_farm_reward_telemetry(
    ctx: ContextTypes.DEFAULT_TYPE, controller, condition_id: str
) -> None:
    """Quiet calibration feed; reward telemetry can never affect trading."""
    try:
        while True:
            try:
                await asyncio.to_thread(_reward_telemetry(ctx).observe, condition_id)
            except Exception:
                # L2 reward data is informative, not a safety dependency.  The
                # quoter must never be stopped or delayed by a stats endpoint.
                log.info("telemetry_unavailable", exc_info=True)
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
        log.exception("telemetry_failed")


async def _notify_farm_fills(
    ctx: ContextTypes.DEFAULT_TYPE, controller, condition_id: str, question: str, started_at: float
) -> None:
    """Notify the owner once for every confirmed fill of the active farm.

    The child quoter writes its signed-order ledger before it trades.  This
    parent-side observer reads only confirmed ledger rows, so it neither places
    nor cancels orders and cannot mistake a pending fill for an execution.
    """
    seen: set[tuple[str, str]] = set()
    try:
        while True:
            rows = await asyncio.to_thread(
                _phase2_store(ctx).confirmed_fills_since, condition_id, started_at
            )
            for row in rows:
                key = (str(row["trade_id"]), str(row["order_id"]))
                if key in seen:
                    continue
                seen.add(key)
                side = str(row["side"]).upper()
                event = {"BUY": "confirmed_buy", "SELL": "confirmed_sell"}.get(
                    side, "confirmed_fill"
                )
                logging.getLogger("lpradar.fills").info(
                    event, extra={"size": float(row["size"]), "price": float(row["price"])}
                )
                action = (
                    "Safety cleanup has started. The bot will attempt a post-only "
                    f"SELL at <b>${float(row['price']):g}</b> and will not sell below "
                    "this purchase price."
                    if side == "BUY"
                    else "This is a confirmed exit fill for a bot order."
                )
                await ctx.bot.send_message(
                    config.ADMIN_CHAT_ID,
                    "✅ <b>Phase 2 order filled</b>\n\n"
                    f"Market: <b>{html.escape(question)}</b>\n"
                    f"Fill: <b>{html.escape(side)} {float(row['size']):g} "
                    f"{html.escape(str(row['outcome']).upper())} @ "
                    f"${float(row['price']):g}</b>\n\n{action}",
                    parse_mode=ParseMode.HTML,
                    reply_markup=InlineKeyboardMarkup(
                        [[InlineKeyboardButton("🗑 Delete", callback_data="phase2:del")]]
                    ),
                )
            if not controller.status().active:
                return
            await asyncio.sleep(2)
    except Exception:
        # Notification outages must never affect the real-money quoter.
        log.exception("fill_notification_failed")
