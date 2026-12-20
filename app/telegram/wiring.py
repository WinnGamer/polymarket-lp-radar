"""Application lifecycle and route registration."""

from __future__ import annotations

import logging
import time

from telegram import (
    BotCommand,
)
from telegram.constants import ParseMode
from telegram.ext import (
    Application,
    CallbackQueryHandler,
    CommandHandler,
)

from .. import config, db
from ..polymarket import Polymarket
from .alerts import alert_job, cmd_pause, cmd_resume
from .farming import cmd_paid
from .filters import cmd_filters, cmd_presets
from .jobs import heartbeat_job, log_job
from .menu import _help_cmd, cmd_start, on_callback
from .scanner import cmd_scan

log = logging.getLogger("lpradar.bot")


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
    log.info("commands_ready")
    # Ping the admin on startup. `restart: always` + the healthcheck bring the
    # bot back after a crash/hang, so an UNEXPECTED "online" ping is the signal
    # that it went down and recovered. Best-effort — never block startup on it.
    if config.ADMIN_CHAT_ID:
        try:
            await app.bot.send_message(
                config.ADMIN_CHAT_ID,
                f"🟢 <b>LP Radar online</b> — started {time.strftime('%H:%M:%S UTC', time.gmtime())}."
                " (An unexpected ping = it restarted after a crash/hang.)",
                parse_mode=ParseMode.HTML,
            )
        except Exception:  # noqa: BLE001 — a failed ping must not stop the bot
            log.warning("owner_ping_failed", exc_info=True)


async def _post_shutdown(app: Application) -> None:
    """Stop an active farm through guarded cleanup before the bot exits."""
    controller = app.bot_data.get("phase2_farm_controller")
    if controller is not None and controller.status().active:
        try:
            await controller.stop("bot shutdown")
        except Exception:  # noqa: BLE001
            log.exception("shutdown_failed")
    pm = app.bot_data.get("pm")
    if pm is not None:
        await pm.aclose()


def build_application() -> Application:
    if config.ADMIN_CHAT_ID <= 0:
        raise ValueError("Set ADMIN_CHAT_ID to your private Telegram user ID")
    app = (
        Application.builder()
        .token(config.TELEGRAM_BOT_TOKEN)
        # Keep panel callbacks responsive during background scans.
        .concurrent_updates(True)
        .post_init(_post_init)
        .post_shutdown(_post_shutdown)
        .build()
    )
    app.bot_data["pm"] = Polymarket()
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("menu", cmd_start))
    app.add_handler(CommandHandler("help", _help_cmd))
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
        app.job_queue.run_repeating(heartbeat_job, interval=config.HEARTBEAT_INTERVAL_SEC, first=5)
    return app
