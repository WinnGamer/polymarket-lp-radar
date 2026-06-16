"""SQLite persistence: users, per-user filters, and alert dedup state."""
from __future__ import annotations

import time

import aiosqlite

from . import config
from .config import Filters

_FILTER_COLS = ["min_lp_pool", "max_spread", "max_min_shares",
                "min_price", "max_price", "max_competition", "enabled"]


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
                category TEXT DEFAULT ''
            )"""
        )
        # Migration for DBs created before the category column existed.
        try:
            await db.execute("ALTER TABLE filters ADD COLUMN category TEXT DEFAULT ''")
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
            await db.execute(
                f"INSERT INTO filters (chat_id, {', '.join(_FILTER_COLS)}) "
                f"VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (chat_id, d.min_lp_pool, d.max_spread, d.max_min_shares,
                 d.min_price, d.max_price, d.max_competition, int(d.enabled)),
            )
        await db.commit()


async def get_filters(chat_id: int) -> Filters:
    async with aiosqlite.connect(config.DB_PATH) as db:
        cur = await db.execute(
            f"SELECT {', '.join(_FILTER_COLS)}, category FROM filters WHERE chat_id = ?",
            (chat_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return Filters()
    return Filters(
        min_lp_pool=row[0], max_spread=row[1], max_min_shares=row[2],
        min_price=row[3], max_price=row[4], max_competition=row[5],
        enabled=bool(row[6]), category=row[7] or "",
    )


async def set_filter(chat_id: int, key: str, value: float) -> None:
    if key not in _FILTER_COLS:
        raise ValueError(f"unknown filter: {key}")
    async with aiosqlite.connect(config.DB_PATH) as db:
        await db.execute(f"UPDATE filters SET {key} = ? WHERE chat_id = ?", (value, chat_id))
        await db.commit()


async def set_filters(chat_id: int, f: Filters) -> None:
    async with aiosqlite.connect(config.DB_PATH) as db:
        await db.execute(
            f"UPDATE filters SET {', '.join(c + ' = ?' for c in _FILTER_COLS)}, "
            "category = ? WHERE chat_id = ?",
            (f.min_lp_pool, f.max_spread, f.max_min_shares, f.min_price,
             f.max_price, f.max_competition, int(f.enabled), f.category, chat_id),
        )
        await db.commit()


async def set_category(chat_id: int, category: str) -> None:
    async with aiosqlite.connect(config.DB_PATH) as db:
        await db.execute(
            "UPDATE filters SET category = ? WHERE chat_id = ?", (category, chat_id))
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
