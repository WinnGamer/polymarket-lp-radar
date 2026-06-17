"""Tests for the scan_log rating-instrumentation table in db.py."""
from __future__ import annotations

import time

import pytest

from app import config, db


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DB_PATH", str(tmp_path / "test.db"))
    yield


def _row(ts, cid, rating=50.0, comp=10.0, htc=24.0):
    # (ts, condition_id, rating, pool, competition, est_daily,
    #  price, min_size, max_spread, hours_to_close)
    return (ts, cid, rating, 100.0, comp, 20.0, 0.5, 250.0, 2.0, htc)


class TestScanLog:
    @pytest.mark.asyncio
    async def test_log_and_read_back(self, tmp_db):
        await db.init()
        now = int(time.time())
        await db.log_scan([_row(now, "c1"), _row(now, "c2", comp=None, htc=None)])
        got = await db.recent_scan_log(limit=10)
        assert len(got) == 2
        cids = {r[1] for r in got}
        assert cids == {"c1", "c2"}
        # NULLs round-trip as None (unknown competition / close time)
        c2 = next(r for r in got if r[1] == "c2")
        assert c2[4] is None and c2[9] is None

    @pytest.mark.asyncio
    async def test_empty_log_is_noop(self, tmp_db):
        await db.init()
        await db.log_scan([])
        assert await db.recent_scan_log() == []

    @pytest.mark.asyncio
    async def test_purge_removes_only_old_rows(self, tmp_db):
        await db.init()
        old = int(time.time()) - 40 * 86400
        new = int(time.time())
        await db.log_scan([_row(old, "old"), _row(new, "new")])
        removed = await db.purge_scan_log(30)
        assert removed == 1
        got = await db.recent_scan_log()
        assert len(got) == 1 and got[0][1] == "new"
