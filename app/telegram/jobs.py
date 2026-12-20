"""Scanner instrumentation and process liveness."""

from __future__ import annotations

import logging
import time

from telegram.ext import (
    ContextTypes,
)

from .. import config, db
from ..polymarket import Polymarket
from ..scanner import (
    RATING_FORMULA_VERSION,
    cache_ages,
    scan,
)

log = logging.getLogger("lpradar.scanner")


async def log_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Background rating instrumentation: snapshot the top markets-by-rating to
    scan_log so the formula's constants can later be tuned against real data.
    Never user-facing; uses a permissive filter to span the whole sector."""
    if not config.SCAN_LOG_ENABLED:
        return
    pm: Polymarket = ctx.application.bot_data["pm"]
    try:
        opps = await scan(pm, config.LOG_FILTERS)
    except Exception:  # noqa: BLE001
        log.exception("snapshot_failed")
        return
    now = int(time.time())
    ages = cache_ages()
    rows = [
        (
            now,
            o.condition_id,
            o.rating,
            o.pool,
            o.competition,
            o.est_daily,
            o.price,
            o.min_size,
            o.max_spread,
            o.hours_to_close,
            o.api_competition,
            o.remaining_reward,
            o.volume_24hr,
            RATING_FORMULA_VERSION,
            o.book_spread,
            o.book_state,
            ages["market"],
            ages["book"],
        )
        for o in opps[: config.LOG_TOP_N]
    ]
    try:
        await db.log_scan(rows)
        await db.purge_scan_log(config.LOG_RETENTION_DAYS)
    except Exception:  # noqa: BLE001
        log.exception("snapshot_write_failed")
        return
    log.info("snapshot_saved", extra={"count": len(rows)})


async def heartbeat_job(ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Touch the liveness file so the Docker healthcheck can detect a hung loop.

    Runs on PTB's job queue, so if the event loop stalls the file stops being
    refreshed and the container is flagged unhealthy. No-op when
    HEARTBEAT_FILE is unset (local/dev/tests)."""
    path = config.HEARTBEAT_FILE
    if not path:
        return
    try:
        with open(path, "w") as fh:
            fh.write(str(int(time.time())))
    except OSError:
        log.warning("heartbeat_write_failed")
