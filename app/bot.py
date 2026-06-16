"""Telegram bot: commands + the periodic alert job."""
from __future__ import annotations

import logging

from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, CommandHandler, ContextTypes

from . import config, db
from .config import Filters, PRESETS
from .polymarket import Polymarket
from .scanner import Opportunity, scan, scan_fresh

log = logging.getLogger("lpradar.bot")

FILTER_HELP = (
    "Filters (use /set <key> <value>):\n"
    "• min_lp_pool — min daily reward pool, $\n"
    "• max_spread — max required spread, ¢\n"
    "• max_min_shares — max order size you tolerate\n"
    "• min_price / max_price — outcome price band\n"
    "• max_competition — max shares already in zone (0 = ignore)"
)


def _fmt_opp(o: Opportunity) -> str:
    comp = f"{o.competition:,.0f} sh" if o.competition is not None else "n/a"
    link = f"https://polymarket.com/market/{o.slug}" if o.slug else ""
    head = f"💰 <b>${o.pool:,.0f}/day</b> pool — {o.question}"
    body = (f"\n   📈 est. ≈${o.est_daily:,.0f}/day · price {o.price:.3f} · "
            f"spread ≤{o.display_spread}¢ · minShares {o.min_size:.0f} · comp {comp}")
    return head + body + (f"\n   {link}" if link else "")


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    await update.message.reply_text(
        "📡 <b>LP Radar</b> — Polymarket liquidity-reward detector.\n\n"
        "I scan every market with an active LP reward pool and alert you when one "
        "fits your filters. Read-only — no wallet, no keys.\n\n"
        "Commands:\n"
        "/scan — top opportunities right now\n"
        "/filters — view your filters\n"
        "/set <key> <value> — change a filter\n"
        "/preset <name> — apply a preset (low-bankroll / balanced / high-pool)\n"
        "/pause /resume — toggle auto-alerts\n",
        parse_mode=ParseMode.HTML,
    )


async def cmd_filters(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    f = await db.get_filters(chat_id)
    text = (
        f"Your filters:\n"
        f"• min_lp_pool = ${f.min_lp_pool:g}\n"
        f"• max_spread = {f.max_spread:g}¢\n"
        f"• max_min_shares = {f.max_min_shares:g}\n"
        f"• min_price = {f.min_price:g}\n"
        f"• max_price = {f.max_price:g}\n"
        f"• max_competition = {f.max_competition:g}\n"
        f"• alerts = {'ON' if f.enabled else 'OFF'}\n\n" + FILTER_HELP
    )
    await update.message.reply_text(text)


async def cmd_set(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    if len(ctx.args) != 2:
        await update.message.reply_text("Usage: /set <key> <value>\n\n" + FILTER_HELP)
        return
    key, raw = ctx.args[0], ctx.args[1]
    try:
        value = float(raw)
    except ValueError:
        await update.message.reply_text("Value must be a number.")
        return
    try:
        await db.set_filter(chat_id, key, value)
    except ValueError:
        await update.message.reply_text(f"Unknown filter '{key}'.\n\n" + FILTER_HELP)
        return
    await update.message.reply_text(f"✅ {key} = {value:g}")


async def cmd_preset(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    await db.upsert_user(chat_id)
    name = ctx.args[0] if ctx.args else ""
    if name not in PRESETS:
        await update.message.reply_text("Presets: " + ", ".join(PRESETS))
        return
    p = PRESETS[name]
    cur = await db.get_filters(chat_id)
    p.enabled = cur.enabled
    await db.set_filters(chat_id, p)
    await update.message.reply_text(f"✅ Applied preset '{name}'. See /filters.")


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
    await update.message.reply_text("⏳ Scanning the LP sector…")
    f = await db.get_filters(chat_id)
    pm: Polymarket = ctx.application.bot_data["pm"]
    try:
        opps = await scan_fresh(pm, f)
    except Exception as e:  # noqa: BLE001
        log.exception("scan failed")
        await update.message.reply_text(f"Scan failed: {e}")
        return
    if not opps:
        await update.message.reply_text("No markets match your filters right now.")
        return
    top = opps[:10]
    text = "🎯 <b>Top opportunities</b>\n\n" + "\n\n".join(_fmt_opp(o) for o in top)
    await update.message.reply_text(text, parse_mode=ParseMode.HTML,
                                    disable_web_page_preview=True)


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
        fresh: list[Opportunity] = []
        for o in opps[:10]:
            if await db.should_alert(chat_id, o.condition_id, o.pool):
                fresh.append(o)
        for o in fresh:
            await db.mark_alerted(chat_id, o.condition_id, o.pool)
        if fresh:
            text = "🚨 <b>New LP opportunities</b>\n\n" + "\n\n".join(_fmt_opp(o) for o in fresh)
            try:
                await ctx.bot.send_message(chat_id, text, parse_mode=ParseMode.HTML,
                                           disable_web_page_preview=True)
            except Exception:  # noqa: BLE001
                log.exception("send_message failed for %s", chat_id)


async def _post_init(app: Application) -> None:
    """Initialise the DB inside PTB's own event loop.

    Doing DB init here (rather than a separate asyncio.run() in main) avoids
    closing the event loop before Application.run_polling() sets one up, which
    on Python 3.12 raised "There is no current event loop in thread 'MainThread'".
    """
    await db.init()
    log.info("DB initialised")


def build_application() -> Application:
    app = (
        Application.builder()
        .token(config.TELEGRAM_BOT_TOKEN)
        .post_init(_post_init)
        .build()
    )
    app.bot_data["pm"] = Polymarket()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_start))
    app.add_handler(CommandHandler("filters", cmd_filters))
    app.add_handler(CommandHandler("set", cmd_set))
    app.add_handler(CommandHandler("preset", cmd_preset))
    app.add_handler(CommandHandler("pause", cmd_pause))
    app.add_handler(CommandHandler("resume", cmd_resume))
    app.add_handler(CommandHandler("scan", cmd_scan))
    app.job_queue.run_repeating(alert_job, interval=config.SCAN_INTERVAL_SEC, first=30)
    return app
