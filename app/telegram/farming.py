"""Owner farm controls, process setup and trade confirmation."""

from __future__ import annotations

import asyncio
import html
import logging
import secrets
import time

from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Update,
)
from telegram.ext import (
    ContextTypes,
)

from .. import config, db
from ..polymarket import Polymarket
from ..scanner import (
    Opportunity,
    scan_rated,
)
from .access import _gate, _is_paid_owner
from .common import _send_or_edit
from .keyboards import _paid_kb
from .notifications import (
    _collect_farm_reward_telemetry,
    _notify_farm_end,
    _notify_farm_fills,
)
from .scanner import _farmable
from .services import _farm_controller, _reward_telemetry

log = logging.getLogger("lpradar.trading")


async def _build_farm_spec(ctx: ContextTypes.DEFAULT_TYPE, chat_id: int, opportunity: Opportunity):
    """Resolve live token routing and run a no-signing quote preflight."""
    from phase2.trading.controller import FarmSpec

    filters = await db.get_filters(chat_id)
    if not _farmable(opportunity, filters):
        raise RuntimeError("market no longer meets your farm filters or safety cap")
    pm: Polymarket = ctx.application.bot_data["pm"]
    market = await pm.clob_market(opportunity.condition_id)
    if market.get("active") is not True or market.get("closed") is not False:
        raise RuntimeError("market is no longer active")
    if market.get("accepting_orders") is not True:
        raise RuntimeError("market is not accepting orders")
    tokens = {
        str(item.get("outcome", "")).upper(): str(item.get("token_id") or "")
        for item in (market.get("tokens") or [])
    }
    if not tokens.get("YES") or not tokens.get("NO"):
        raise RuntimeError("market does not expose a YES/NO token pair")
    rewards = market.get("rewards") or {}
    min_size = float(rewards.get("min_size") or opportunity.min_size)
    if min_size <= 0:
        raise RuntimeError("market has no valid reward minimum")
    spec = FarmSpec(
        opportunity.condition_id,
        tokens["YES"],
        tokens["NO"],
        opportunity.question,
        min_size,
        min_size,
        bool(market.get("neg_risk")),
        min_rating=float(filters.min_rating),
        min_expected_daily=max(config.MIN_PAYOUT_PER_DAY, float(filters.min_expected_payout)),
    )
    await _farm_controller(ctx).preflight(spec)
    return spec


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
    percent = (
        f"{telemetry.earning_percentage:.4g}%"
        if telemetry.earning_percentage is not None
        else "not currently scoring"
    )
    confirmed = (
        f"${telemetry.confirmed_earnings:.6g} pUSD"
        if telemetry.confirmed_earnings is not None
        else "not yet reported"
    )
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
        _paid_kb(status),
    )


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
            "repriced below its fill price."
        )
        await _send_or_edit(update, text, _paid_kb(status))
    except Exception as exc:  # noqa: BLE001
        log.exception("panel_failed")
        await _send_or_edit(
            update,
            "⚙️ <b>Phase 2 is not ready</b>\n\n"
            f"{html.escape(str(exc))}\n\nTrading remains <b>PAUSED</b>.",
            _paid_kb(),
        )


async def cmd_paid(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    if not await _gate(update) or not _is_paid_owner(update.effective_chat.id):
        return
    await _show_paid(update, ctx)


async def farm_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle an authenticated owner callback. Retired controls expire here."""
    q = update.callback_query
    chat_id = update.effective_chat.id
    data = q.data or ""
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
                candidates = ctx.application.bot_data.get("phase2_candidates", {}).get(chat_id, {})
                opportunity = candidates.get(index)
                if opportunity is None:
                    raise RuntimeError("scan result expired; scan again")
                await q.answer("Running live paper preflight…")
                spec = await _build_farm_spec(ctx, chat_id, opportunity)
                nonce = secrets.token_hex(4)
                ctx.application.bot_data.setdefault("phase2_pending_farms", {})[nonce] = (
                    chat_id,
                    spec,
                )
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
                    _paid_kb(confirm="farm", nonce=nonce),
                )
                return
            if data.startswith("paid:farm:yes:"):
                nonce = data.rsplit(":", 1)[1]
                pending = ctx.application.bot_data.get("phase2_pending_farms", {}).pop(nonce, None)
                if pending is None or pending[0] != chat_id:
                    raise RuntimeError("farm confirmation expired")
                await q.answer("Starting guarded farm…")
                await q.edit_message_text(
                    "⏳ Starting safety channels and final profitability check…"
                )
                farm_started_at = time.time()
                status = await controller.start(pending[1])
                ctx.application.create_task(
                    _collect_farm_reward_telemetry(ctx, controller, status.condition_id),
                    name="phase2-reward-telemetry",
                )
                ctx.application.create_task(
                    _notify_farm_fills(
                        ctx, controller, status.condition_id, pending[1].question, farm_started_at
                    ),
                    name="phase2-fill-notification",
                )
                ctx.application.create_task(
                    _notify_farm_end(ctx, controller, status.condition_id),
                    name="phase2-farm-notification",
                )
                await _show_paid(update, ctx)
                return
            if data == "paid:stop":
                await q.answer()
                await _send_or_edit(
                    update,
                    "🛑 <b>Stop farming?</b>\n\n"
                    "The bot will signal the quoter, cancel all registered orders, "
                    "reconcile orders/trades and return to PAUSED.",
                    _paid_kb(confirm="stop"),
                )
                return
            if data == "paid:stop:yes":
                await q.answer("Stopping and reconciling…")
                await q.edit_message_text("⏳ Cancelling orders and reconciling CLOB state…")
                await controller.stop()
                await _show_paid(update, ctx)
                return
            await q.answer("This Phase 2 control has expired", show_alert=True)
            await _show_paid(update, ctx)
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("farm_action_failed")
            await q.answer("Phase 2 action failed", show_alert=True)
            await _send_or_edit(
                update,
                "❌ <b>Phase 2 action failed</b>\n\n"
                f"{html.escape(str(exc))}\n\nTrading remains fail-closed.",
                InlineKeyboardMarkup([[InlineKeyboardButton("Back", callback_data="menu:paid")]]),
            )
            return
