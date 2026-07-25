"""SQLite persistence: users, per-user filters, and alert dedup state."""
from __future__ import annotations

import time
from contextlib import asynccontextmanager

import aiosqlite

from . import config
from .config import Filters


@asynccontextmanager
async def _connect():
    """Open a connection with WAL + busy_timeout set, so concurrent handlers
    (alert_job, scan, admin commands) retry-and-wait on a lock instead of
    immediately raising "database is locked". See config.DB_BUSY_TIMEOUT_MS.
    """
    async with aiosqlite.connect(config.DB_PATH) as db:
        await db.execute("PRAGMA journal_mode=WAL")
        await db.execute(f"PRAGMA busy_timeout={config.DB_BUSY_TIMEOUT_MS}")
        yield db

_FILTER_COLS = ["min_lp_pool", "max_spread", "max_min_shares",
                "min_price", "max_price", "min_rating",
                "enabled", "min_hours_to_close", "top_n",
                "alert_interval_sec", "min_expected_payout",
                "max_competition"]
# Columns that must round-trip as ints (everything else is stored as REAL).
_INT_COLS = {"enabled", "top_n"}


async def init() -> None:
    async with _connect() as db:
        await db.execute(
            """CREATE TABLE IF NOT EXISTS users (
                chat_id INTEGER PRIMARY KEY,
                created_at INTEGER
            )"""
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS filters (
                chat_id INTEGER PRIMARY KEY,
                min_lp_pool REAL, max_spread REAL, max_min_shares REAL,
                min_price REAL, max_price REAL,
                enabled INTEGER,
                min_hours_to_close REAL DEFAULT 0,
                category TEXT DEFAULT '',
                term TEXT DEFAULT '',
                top_n INTEGER DEFAULT 5,
                alert_interval_sec REAL DEFAULT 1800
            )"""
        )
        # Migrations for DBs created before a column existed.
        for ddl in (
            "ALTER TABLE filters ADD COLUMN category TEXT DEFAULT ''",
            "ALTER TABLE filters ADD COLUMN min_hours_to_close REAL DEFAULT 0",
            "ALTER TABLE filters ADD COLUMN term TEXT DEFAULT ''",
            "ALTER TABLE filters ADD COLUMN top_n INTEGER DEFAULT 5",
            "ALTER TABLE filters ADD COLUMN min_rating REAL DEFAULT 0",
            "ALTER TABLE filters ADD COLUMN alert_interval_sec REAL DEFAULT 1800",
            "ALTER TABLE filters ADD COLUMN min_expected_payout REAL DEFAULT 0",
            "ALTER TABLE filters ADD COLUMN max_competition REAL DEFAULT 0",
        ):
            try:
                await db.execute(ddl)
            except Exception:  # noqa: BLE001 - column already present
                pass
        await db.execute(
            """CREATE TABLE IF NOT EXISTS alerts (
                chat_id INTEGER, condition_id TEXT,
                last_pool REAL, alerted_at INTEGER,
                PRIMARY KEY (chat_id, condition_id)
            )"""
        )
        # Per-user alert board: the single self-updating digest message we edit
        # in place. msg_id = the Telegram message to edit; last_ts = when we last
        # ran a digest for this user (drives the per-user interval gate); sig =
        # signature of the last board content (skip no-op edits / detect change).
        await db.execute(
            """CREATE TABLE IF NOT EXISTS alert_state (
                chat_id INTEGER PRIMARY KEY,
                msg_id INTEGER,
                last_ts INTEGER,
                sig TEXT
            )"""
        )
        await db.execute(
            """CREATE TABLE IF NOT EXISTS invite_codes (
                code TEXT PRIMARY KEY,
                created_at INTEGER NOT NULL,
                used_by_chat_id INTEGER,
                used_at INTEGER
            )"""
        )
        # Rating instrumentation: one row per market per periodic snapshot, so
        # the rating formula can later be validated/tuned against real data.
        await db.execute(
            """CREATE TABLE IF NOT EXISTS scan_log (
                ts INTEGER NOT NULL,
                condition_id TEXT NOT NULL,
                rating REAL, pool REAL, competition REAL,
                est_daily REAL, price REAL, min_size REAL,
                max_spread REAL, hours_to_close REAL,
                api_competition REAL, remaining_reward REAL
            )"""
        )
        # Migrations for scan_log columns added after the table first shipped.
        for ddl in (
            "ALTER TABLE scan_log ADD COLUMN api_competition REAL",
            "ALTER TABLE scan_log ADD COLUMN remaining_reward REAL",
            "ALTER TABLE scan_log ADD COLUMN volume_24hr REAL",
            "ALTER TABLE scan_log ADD COLUMN formula_version TEXT",
            "ALTER TABLE scan_log ADD COLUMN book_spread REAL",
            "ALTER TABLE scan_log ADD COLUMN book_state TEXT",
            "ALTER TABLE scan_log ADD COLUMN market_cache_age_sec REAL",
            "ALTER TABLE scan_log ADD COLUMN book_cache_age_sec REAL",
        ):
            try:
                await db.execute(ddl)
            except Exception:  # noqa: BLE001 - column already present
                pass
        await db.execute(
            "CREATE INDEX IF NOT EXISTS idx_scan_log_ts ON scan_log(ts)")
        await db.commit()


async def upsert_user(chat_id: int) -> None:
    async with _connect() as db:
        await db.execute(
            "INSERT OR IGNORE INTO users (chat_id, created_at) VALUES (?, ?)",
            (chat_id, int(time.time())),
        )
        cur = await db.execute("SELECT 1 FROM filters WHERE chat_id = ?", (chat_id,))
        if await cur.fetchone() is None:
            d = config.DEFAULT_FILTERS
            placeholders = ", ".join("?" * (len(_FILTER_COLS) + 1))
            vals = [chat_id] + [
                int(getattr(d, c)) if c in _INT_COLS else getattr(d, c)
                for c in _FILTER_COLS
            ]
            await db.execute(
                f"INSERT INTO filters (chat_id, {', '.join(_FILTER_COLS)}) "
                f"VALUES ({placeholders})",
                vals,
            )
        await db.commit()


async def get_filters(chat_id: int) -> Filters:
    async with _connect() as db:
        cur = await db.execute(
            f"SELECT {', '.join(_FILTER_COLS)}, category, term "
            "FROM filters WHERE chat_id = ?",
            (chat_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return Filters()
    data = dict(zip(_FILTER_COLS, row))
    data["enabled"] = bool(data["enabled"])
    data["top_n"] = int(data["top_n"] or 5)
    cat = row[len(_FILTER_COLS)]
    term = row[len(_FILTER_COLS) + 1]
    return Filters(category=cat or "", term=term or "", **data)


async def set_filter(chat_id: int, key: str, value: float) -> None:
    if key not in _FILTER_COLS:
        raise ValueError(f"unknown filter: {key}")
    async with _connect() as db:
        await db.execute(f"UPDATE filters SET {key} = ? WHERE chat_id = ?", (value, chat_id))
        await db.commit()


async def set_filters(chat_id: int, f: Filters) -> None:
    async with _connect() as db:
        vals = [
            int(getattr(f, c)) if c in _INT_COLS else getattr(f, c)
            for c in _FILTER_COLS
        ] + [f.category, f.term, chat_id]
        await db.execute(
            f"UPDATE filters SET {', '.join(c + ' = ?' for c in _FILTER_COLS)}, "
            "category = ?, term = ? WHERE chat_id = ?",
            vals,
        )
        await db.commit()


async def set_category(chat_id: int, category: str) -> None:
    async with _connect() as db:
        await db.execute(
            "UPDATE filters SET category = ? WHERE chat_id = ?", (category, chat_id))
        await db.commit()


async def set_term(chat_id: int, term: str) -> None:
    async with _connect() as db:
        await db.execute(
            "UPDATE filters SET term = ? WHERE chat_id = ?", (term, chat_id))
        await db.commit()


async def enabled_users() -> list[int]:
    async with _connect() as db:
        cur = await db.execute("SELECT chat_id FROM filters WHERE enabled = 1")
        return [r[0] for r in await cur.fetchall()]


def _is_alertable(pool: float, row: tuple | None, now: int) -> bool:
    """Whether a market should ping: never alerted, cooldown elapsed, or pool
    moved enough since last alert."""
    if row is None:
        return True
    last_pool, alerted_at = row
    if now - alerted_at >= config.ALERT_COOLDOWN_SEC:
        return True
    return (last_pool > 0
            and abs(pool - last_pool) / last_pool >= config.POOL_CHANGE_REALERT)


async def should_alert_many(chat_id: int,
                            items: list[tuple[str, float]]) -> set[str]:
    """Return the subset of ``condition_id``s that warrant a fresh ping.

    One SELECT for the whole board (vs one connection per market): looks up the
    last-alert row for every market at once, then applies the same rule as the
    old per-market ``should_alert``.
    """
    if not items:
        return set()
    now = int(time.time())
    ids = [cid for cid, _ in items]
    placeholders = ",".join("?" * len(ids))
    existing: dict[str, tuple] = {}
    async with _connect() as db:
        cur = await db.execute(
            "SELECT condition_id, last_pool, alerted_at FROM alerts "
            f"WHERE chat_id = ? AND condition_id IN ({placeholders})",
            (chat_id, *ids),
        )
        for cid, last_pool, alerted_at in await cur.fetchall():
            existing[cid] = (last_pool, alerted_at)
    return {cid for cid, pool in items
            if _is_alertable(pool, existing.get(cid), now)}


async def mark_alerted_many(chat_id: int,
                            items: list[tuple[str, float]]) -> None:
    """Record the alert time/pool for a whole board in one transaction."""
    if not items:
        return
    now = int(time.time())
    rows = [(chat_id, cid, pool, now) for cid, pool in items]
    async with _connect() as db:
        await db.executemany(
            "INSERT OR REPLACE INTO alerts (chat_id, condition_id, last_pool, alerted_at) "
            "VALUES (?, ?, ?, ?)",
            rows,
        )
        await db.commit()


async def get_alert_state(chat_id: int) -> tuple[int | None, int, str]:
    """Return (msg_id, last_ts, sig) for the user's alert board.

    Defaults to (None, 0, "") when the user has no board yet, so the first
    alert cycle posts a fresh message and isn't gated by the interval.
    """
    async with _connect() as db:
        cur = await db.execute(
            "SELECT msg_id, last_ts, sig FROM alert_state WHERE chat_id = ?",
            (chat_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return None, 0, ""
    return row[0], int(row[1] or 0), row[2] or ""


async def set_alert_state(chat_id: int, msg_id: int | None,
                          last_ts: int, sig: str) -> None:
    async with _connect() as db:
        await db.execute(
            "INSERT OR REPLACE INTO alert_state (chat_id, msg_id, last_ts, sig) "
            "VALUES (?, ?, ?, ?)",
            (chat_id, msg_id, last_ts, sig),
        )
        await db.commit()


# --- invite-code access control -----------------------------------------

async def is_user_allowed(chat_id: int) -> bool:
    """True if the user has access (admin or used a valid invite code)."""
    if config.ADMIN_CHAT_ID and chat_id == config.ADMIN_CHAT_ID:
        return True
    async with _connect() as db:
        cur = await db.execute(
            "SELECT 1 FROM invite_codes WHERE used_by_chat_id = ?", (chat_id,))
        return await cur.fetchone() is not None


async def create_invite_codes(codes: list[str]) -> None:
    now = int(time.time())
    async with _connect() as db:
        await db.executemany(
            "INSERT OR IGNORE INTO invite_codes (code, created_at) VALUES (?, ?)",
            [(c, now) for c in codes],
        )
        await db.commit()


async def use_invite_code(code: str, chat_id: int) -> str:
    """Try to claim a code. Returns: 'ok' | 'already_member' | 'invalid' | 'used' | 'full'."""
    if config.ADMIN_CHAT_ID and chat_id == config.ADMIN_CHAT_ID:
        return "already_member"
    async with _connect() as db:
        cur = await db.execute(
            "SELECT 1 FROM invite_codes WHERE used_by_chat_id = ?", (chat_id,))
        if await cur.fetchone():
            return "already_member"
        cur = await db.execute(
            "SELECT used_by_chat_id FROM invite_codes WHERE code = ?", (code,))
        row = await cur.fetchone()
        if row is None:
            return "invalid"
        if row[0] is not None:
            return "used"
        cur = await db.execute(
            "SELECT COUNT(*) FROM invite_codes WHERE used_by_chat_id IS NOT NULL")
        if (await cur.fetchone())[0] >= config.MAX_USERS:
            return "full"
        await db.execute(
            "UPDATE invite_codes SET used_by_chat_id = ?, used_at = ? WHERE code = ?",
            (chat_id, int(time.time()), code),
        )
        await db.commit()
        return "ok"


async def count_allowed_users() -> int:
    async with _connect() as db:
        cur = await db.execute(
            "SELECT COUNT(*) FROM invite_codes WHERE used_by_chat_id IS NOT NULL")
        return (await cur.fetchone())[0]


async def revoke_by_code(code: str) -> int | None:
    """Delete the code and return the chat_id it was used by (or None).

    Also disables alerts (``filters.enabled = 0``) for that chat_id, in the
    same transaction, so a revoked user's background board immediately stops
    — otherwise they'd keep receiving ``alert_job()`` pushes (which only
    reads ``enabled_users()``/``filters``, never re-checks invite access)
    even though bot commands are already locked out via ``is_user_allowed``.
    """
    async with _connect() as db:
        cur = await db.execute(
            "SELECT used_by_chat_id FROM invite_codes WHERE code = ?", (code,))
        row = await cur.fetchone()
        if row is None:
            return None
        chat_id = row[0]
        await db.execute("DELETE FROM invite_codes WHERE code = ?", (code,))
        if chat_id is not None:
            await db.execute(
                "UPDATE filters SET enabled = 0 WHERE chat_id = ?", (chat_id,))
        await db.commit()
        return chat_id


async def revoke_by_chat_id(chat_id: int) -> bool:
    """Remove all codes claimed by this user and disable their alerts.

    Returns True if any invite code was removed. Both statements run in one
    transaction — see ``revoke_by_code`` for why ``filters.enabled`` must be
    cleared alongside the invite-code delete.
    """
    async with _connect() as db:
        cur = await db.execute(
            "DELETE FROM invite_codes WHERE used_by_chat_id = ?", (chat_id,))
        removed = cur.rowcount > 0
        await db.execute(
            "UPDATE filters SET enabled = 0 WHERE chat_id = ?", (chat_id,))
        await db.commit()
        return removed


async def list_invite_codes() -> list[tuple]:
    """Return all codes: (code, created_at, used_by_chat_id, used_at)."""
    async with _connect() as db:
        cur = await db.execute(
            "SELECT code, created_at, used_by_chat_id, used_at "
            "FROM invite_codes ORDER BY created_at DESC")
        return await cur.fetchall()


# --- rating instrumentation (scan_log) -----------------------------------

_SCAN_LOG_COLS = ("ts", "condition_id", "rating", "pool", "competition",
                  "est_daily", "price", "min_size", "max_spread", "hours_to_close",
                  "api_competition", "remaining_reward", "volume_24hr",
                  "formula_version", "book_spread", "book_state",
                  "market_cache_age_sec", "book_cache_age_sec")


async def log_scan(rows: list[tuple]) -> None:
    """Append snapshot rows to scan_log. Each row matches _SCAN_LOG_COLS order."""
    if not rows:
        return
    async with _connect() as db:
        await db.executemany(
            f"INSERT INTO scan_log ({', '.join(_SCAN_LOG_COLS)}) "
            f"VALUES ({', '.join('?' * len(_SCAN_LOG_COLS))})",
            rows,
        )
        await db.commit()


async def purge_scan_log(max_age_days: float) -> int:
    """Delete scan_log rows older than max_age_days. Returns rows removed."""
    cutoff = int(time.time()) - int(max_age_days * 86400)
    async with _connect() as db:
        cur = await db.execute("DELETE FROM scan_log WHERE ts < ?", (cutoff,))
        await db.commit()
        return cur.rowcount


async def recent_scan_log(limit: int = 100) -> list[tuple]:
    """Most-recent scan_log rows (newest first) — for the offline analysis script."""
    async with _connect() as db:
        cur = await db.execute(
            f"SELECT {', '.join(_SCAN_LOG_COLS)} FROM scan_log "
            "ORDER BY ts DESC LIMIT ?", (limit,))
        return await cur.fetchall()
