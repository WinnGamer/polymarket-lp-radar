# polymarket-lp-radar

24/7 detector that scans **all** Polymarket markets with an active LP-reward pool, scores each opportunity, and alerts via Telegram.

## What it does

1. **Full sweep** — paginates the public Gamma API across every open market, keeps only those with an active CLOB reward pool (`clobRewards[].rewardsDailyRate > 0`).
2. **User filters** — `min_shares`, `min_lp_pool`, `max_spread`, `price_range`, etc. (per-user presets).
3. **Competition pass** — for markets passing coarse filters, pulls the orderbook and estimates how much liquidity already sits inside the reward zone (`max_spread` from midpoint).
4. **Opportunity score** — `dailyPool / (liquidityInZone + yourCapital) * fit`.
5. **Alert** — pushes new/changed opportunities to Telegram, with dedup so it never spams.

Public API only — **no wallet keys required** for the detector. Read-only.

## Status

MVP scaffold. See `PLAN.md` for full architecture, scoring math, and roadmap.

## Stack

- Python core (`py-clob-client` + Gamma REST)
- `python-telegram-bot` for the interface
- PostgreSQL for users/filters/alert state
- Docker for 24/7 deployment on a VPS

## Quick prototype (TypeScript)

See `prototype/scan.ts` — fetches all reward markets right now and prints the top opportunities. No setup, no keys.

```bash
npx tsx prototype/scan.ts
```

## Disclaimer

The detector only finds opportunities. Actually farming LP rewards (the paid auto-version) involves market-making risk (adverse selection) and is not guaranteed profit. Use at your own risk and check Polymarket availability in your jurisdiction.
