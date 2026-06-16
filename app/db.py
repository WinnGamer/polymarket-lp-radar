"""SQLite persistence: users, per-user filters, and alert dedup state."""
from __future__ import annotations

import time

import aiosqlite

from . import config
from .config import Filters

_FILTER_COLS = ["min_lp_pool", "max_spread", "max_min_shares",
                "min_price", "max_price", "max_competition", "enabled",
                "min_hours_to_close", "top_n"]
# Columns that must round-trip as ints (everything else is stored as REAL).
_INT_COLS = {"enabled", "top_n"}


async def init() -> None:
    async with aiosqlite.connect(config.DB_PATH) as db:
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
                min_price REAL, max_price REAL, max_competition REAL,
                enabled INTEGER,
                min_hours_to_close REAL DEFAULT 0,
                category TEXT DEFAULT '',
                term TEXT DEFAULT '',
                top_n INTEGER DEFAULT 5
            )"""
        )
        # Migrations for DBs created before a column existed.
        for ddl in (
            "ALTER TABLE filters ADD COLUMN category TEXT DEFAULT ''",
            "ALTER TABLE filters ADD COLUMN min_hours_to_close REAL DEFAULT 0",
            "ALTER TABLE filters ADD COLUMN term TEXT DEFAULT ''",
            "ALTER TABLE filters ADD COLUMN top_n INTEGER DEFAULT 5",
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
        await db.commit()


async def upsert_user(chat_id: int) -> None:
    async with aiosqlite.connect(config.DB_PATH) as db:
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
    async with aiosqlite.connect(config.DB_PATH) as db:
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
    async with aiosqlite.connect(config.DB_PATH) as db:
        await db.execute(f"UPDATE filters SET {key} = ? WHERE chat_id = ?", (value, chat_id))
        await db.commit()


async def set_filters(chat_id: int, f: Filters) -> None:
    async with aiosqlite.connect(config.DB_PATH) as db:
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
    async with aiosqlite.connect(config.DB_PATH) as db:
        await db.execute(
            "UPDATE filters SET category = ? WHERE chat_id = ?", (category, chat_id))
        await db.commit()


async def set_term(chat_id: int, term: str) -> None:
    async with aiosqlite.connect(config.DB_PATH) as db:
        await db.execute(
            "UPDATE filters SET term = ? WHERE chat_id = ?", (term, chat_id))
        await db.commit()


async def enabled_users() -> list[int]:
    async with aiosqlite.connect(config.DB_PATH) as db:
        cur = await db.execute("SELECT chat_id FROM filters WHERE enabled = 1")
        return [r[0] for r in await cur.fetchall()]


async def should_alert(chat_id: int, condition_id: str, pool: float) -> bool:
    """True if this market wasn't alerted recently, or its pool moved enough."""
    now = int(time.time())
    async with aiosqlite.connect(config.DB_PATH) as db:
        cur = await db.execute(
            "SELECT last_pool, alerted_at FROM alerts WHERE chat_id = ? AND condition_id = ?",
            (chat_id, condition_id),
        )
        row = await cur.fetchone()
    if row is None:
        return True
    last_pool, alerted_at = row
    if now - alerted_at >= config.ALERT_COOLDOWN_SEC:
        return True
    if last_pool > 0 and abs(pool - last_pool) / last_pool >= config.POOL_CHANGE_REALERT:
        return True
    return False


async def mark_alerted(chat_id: int, condition_id: str, pool: float) -> None:
    async with aiosqlite.connect(config.DB_PATH) as db:
        await db.execute(
            "INSERT OR REPLACE INTO alerts (chat_id, condition_id, last_pool, alerted_at) "
            "VALUES (?, ?, ?, ?)",
            (chat_id, condition_id, pool, int(time.time())),
        )
        await db.commit()
