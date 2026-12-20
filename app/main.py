"""Entrypoint: start the Telegram bot with its periodic alert job.

DB initialisation happens in the bot Application's post_init hook (see telegram/wiring.py)
so it runs inside PTB's own event loop. Calling asyncio.run() here first would
close that loop and break run_polling() on Python 3.12.
"""
from __future__ import annotations

import logging

from telegram import Update

from . import config
from .bot import build_application
from .observability import operational_logs

log = logging.getLogger("lpradar")


def main() -> None:
    if not config.TELEGRAM_BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set. See .env.example.")
    app = build_application()
    log.info("startup")
    # Must include callback_query (and everything else) or inline-keyboard
    # button presses never reach the bot — only messages do.
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    with operational_logs():
        main()
