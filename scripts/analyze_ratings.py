#!/usr/bin/env python3
"""Offline analysis of the background scan_log (rating instrumentation).

Run it by hand whenever you want to sanity-check the rating formula against the
data it's been quietly collecting. Read-only — never writes.

    python3 scripts/analyze_ratings.py [path/to/lpradar.db]

Default DB path is $DB_PATH or ./lpradar.db. On the droplet the live DB lives in
the Docker volume; copy it out first, e.g.:

    docker compose cp lp-radar:/data/lpradar.db ./lpradar.db
    python3 scripts/analyze_ratings.py ./lpradar.db

What it shows (Level-1 checks — stability/distribution, not proven profit):
  * how many snapshots, over what time span
  * rating distribution across tiers (are they all bunched up?)
  * share of rows with live vs estimated competition
  * for markets seen in >1 snapshot: did high-rated ones keep low competition?
"""
from __future__ import annotations

import os
import sqlite3
import sys
from collections import defaultdict

TIERS = [(80, "S"), (66, "A"), (52, "B"), (38, "C"), (0, "D")]


def tier(rating: float) -> str:
    for thr, name in TIERS:
        if rating >= thr:
            return name
    return "D"


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("DB_PATH", "lpradar.db")
    if not os.path.exists(path):
        sys.exit(f"DB not found: {path}")
    con = sqlite3.connect(path)
    # formula_version added 2026-07-07; tolerate older DBs that lack it.
    has_ver = any(c[1] == "formula_version"
                  for c in con.execute("PRAGMA table_info(scan_log)").fetchall())
    ver_sel = "formula_version" if has_ver else "NULL"
    rows = con.execute(
        f"SELECT ts, condition_id, rating, pool, competition, est_daily, "
        f"hours_to_close, {ver_sel} FROM scan_log ORDER BY ts"
    ).fetchall()
    if not rows:
        sys.exit("scan_log is empty — let the bot run a few snapshots first.")

    n = len(rows)
    t0, t1 = rows[0][0], rows[-1][0]
    span_h = (t1 - t0) / 3600.0
    print(f"rows: {n}   span: {span_h:.1f}h   "
          f"distinct markets: {len({r[1] for r in rows})}")

    # Formula epochs: a rating change makes older rows a different baseline.
    # Calibrate on the LATEST version only — earlier rows used a different formula.
    ver_counts: dict[str, int] = defaultdict(int)
    for r in rows:
        ver_counts[r[7] or "(pre-versioning)"] += 1
    if len(ver_counts) > 1:
        print("\n⚠️  multiple formula versions present — tune on the latest only:")
        for v, c in sorted(ver_counts.items()):
            print(f"    {v}: {c} rows")
        latest = max((r[7] for r in rows if r[7]), default=None)
        if latest:
            rows = [r for r in rows if r[7] == latest]
            print(f"→ analysing only the latest ({latest}): {len(rows)} rows")

    m = len(rows)  # count after version filtering

    def _dist(subset, label):
        if not subset:
            return
        by: dict[str, int] = defaultdict(int)
        for r in subset:
            by[tier(r[2])] += 1
        mx = max(r[2] for r in subset)
        print(f"\nrating distribution — {label} (n={len(subset)}, max {mx}):")
        for _thr, name in TIERS:
            c = by[name]
            bar = "#" * round(40 * c / len(subset))
            print(f"  {name}: {c:5d} {bar}")

    _dist(rows, "ALL logged (top-100 by rating, mostly UNmeasured comp)")

    # competition coverage
    live_rows = [r for r in rows if r[4] is not None]
    live = len(live_rows)
    print(f"\ncompetition: {live}/{m} live ({100*live/m:.0f}%), {m-live} estimated")

    # The displayed top slice is always booked (two-pass), so the MEASURED subset
    # is closest to what users actually see — judge tier calibration against THIS.
    _dist(live_rows, "MEASURED markets only (live competition)")

    # stability: markets seen in >1 snapshot — did rating predict comp staying low?
    seen: dict[str, list] = defaultdict(list)
    for r in rows:
        cid, rating, comp = r[1], r[2], r[4]
        seen[cid].append((rating, comp))
    repeated = {k: v for k, v in seen.items() if len(v) > 1 and all(c is not None for _, c in v)}
    if repeated:
        hi = [v for v in repeated.values() if v[0][0] >= 66]   # first-seen A/S
        lo = [v for v in repeated.values() if v[0][0] < 52]    # first-seen C/D
        def avg_comp_change(group):
            deltas = [v[-1][1] - v[0][1] for v in group]
            return sum(deltas) / len(deltas) if deltas else float("nan")
        print(f"\nstability (markets in >1 snapshot, {len(repeated)} of them):")
        print(f"  high-rated (A/S) avg competition change: {avg_comp_change(hi):+.0f} sh "
              f"(n={len(hi)})")
        print(f"  low-rated  (C/D) avg competition change: {avg_comp_change(lo):+.0f} sh "
              f"(n={len(lo)})")
        print("  (if the formula is sound, high-rated markets should not get "
              "crowded faster than low-rated ones)")
    con.close()


if __name__ == "__main__":
    main()
