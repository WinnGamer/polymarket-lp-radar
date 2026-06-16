"""Entrypoint: start the Telegram bot with its periodic alert job.

DB initialisation happens in the bot Application's post_init hook (see bot.py)
so it runs inside PTB's own event loop. Calling asyncio.run() here first would
close that loop and break run_polling() on Python 3.12.
"""
from __future__ import annotations

import logging

from . import config
from .bot import build_application

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("lpradar")


def main() -> None:
    if not config.TELEGRAM_BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set. See .env.example.")
    app = build_application()
    log.info("LP Radar starting. Scan interval=%ss", config.SCAN_INTERVAL_SEC)
    app.run_polling(allowed_updates=["message"])


if __name__ == "__main__":
    main()
