"""Entrypoint: init DB, start the Telegram bot with its periodic alert job."""
from __future__ import annotations

import asyncio
import logging

from . import config, db
from .bot import build_application

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("lpradar")


def main() -> None:
    if not config.TELEGRAM_BOT_TOKEN:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set. See .env.example.")
    # asyncio.run() is the correct way in Python 3.10+ (get_event_loop is deprecated)
    asyncio.run(db.init())
    app = build_application()
    log.info("LP Radar starting. Scan interval=%ss", config.SCAN_INTERVAL_SEC)
    app.run_polling(allowed_updates=["message"])


if __name__ == "__main__":
    main()
