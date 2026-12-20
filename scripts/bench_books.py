"""Benchmark the competition book pass: per-market GET /book vs batched POST /books.

Run against the live CLOB API (read-only). Prints request count + wall time for
both approaches over the same set of real reward markets, so the win from
batching is measurable ("before/after").

    python3.12 -m scripts.bench_books [N]

N defaults to config.MAX_BOOKS_PER_SCAN.
"""
from __future__ import annotations

import asyncio
import sys
import time

from app import config
from app.polymarket import Polymarket


async def main(n: int) -> None:
    pm = Polymarket()
    try:
        markets = await pm.fetch_reward_markets()
        markets.sort(key=lambda m: m.pool, reverse=True)
        head = [m for m in markets if m.token_id_yes][:n]
        print(f"reward markets: {len(markets)} | benchmarking top {len(head)} by pool\n")

        # --- OLD: one GET /book per market (still bounded-concurrent) ---
        pm.requests = 0
        t0 = time.perf_counter()
        old: dict[str, float | None] = {}
        for m in head:
            old[m.token_id_yes] = await pm.competition_in_zone(m)  # single fetch
        old_reqs = pm.requests
        old_dt = time.perf_counter() - t0

        # --- NEW: one batched POST /books, then measure locally ---
        pm.requests = 0
        t0 = time.perf_counter()
        books = await pm.get_books([m.token_id_yes for m in head])
        new: dict[str, float | None] = {}
        for m in head:
            new[m.token_id_yes] = await pm.competition_in_zone(
                m, book=books.get(m.token_id_yes))
        new_reqs = pm.requests
        new_dt = time.perf_counter() - t0

        measured_old = sum(1 for v in old.values() if v is not None)
        measured_new = sum(1 for v in new.values() if v is not None)
        agree = sum(1 for m in head
                    if old[m.token_id_yes] == new[m.token_id_yes])

        print(f"{'':10} {'requests':>10} {'time(s)':>10} {'measured':>10}")
        print(f"{'OLD GET':10} {old_reqs:>10} {old_dt:>10.2f} {measured_old:>10}")
        print(f"{'NEW POST':10} {new_reqs:>10} {new_dt:>10.2f} {measured_new:>10}")
        print(f"\nrequests: {old_reqs} → {new_reqs}  "
              f"({old_reqs / max(new_reqs, 1):.0f}x fewer)")
        print(f"results agree on {agree}/{len(head)} markets "
              f"(BOOKS_BATCH_SIZE={config.BOOKS_BATCH_SIZE}, "
              f"BOOK_CONCURRENCY={config.BOOK_CONCURRENCY})")
    finally:
        await pm.aclose()


if __name__ == "__main__":
    n = int(sys.argv[1]) if len(sys.argv) > 1 else config.MAX_BOOKS_PER_SCAN
    asyncio.run(main(n))
