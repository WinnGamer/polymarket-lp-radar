# Runtime data, cache and calibration

This document separates the detector's convenient read cache from the data
that is safe to use while real money is at risk.

## Detector cache (current)

The in-process detector cache is shared by Telegram scans and alert cycles:

| Data | Default TTL | Source | Purpose |
| --- | ---: | --- | --- |
| Reward-market metadata | 120 seconds | CLOB sampling markets | market list, reward rules, static metadata |
| Rewards overlay | 900 seconds | CLOB rewards endpoints | sponsor/native pool, volume and Polymarket competitiveness |
| Orderbooks | 30 seconds | batched CLOB `POST /books` | live display price, spread and competition |
| Interactive Scan orderbook | 20 seconds maximum | batched CLOB `POST /books` | refresh a user's visible cards without repeating the full sweep |
| Event title/slug | 1 hour | Gamma | presentation only |

The values are configured through `MARKET_CACHE_TTL_SEC`, `OVERLAY_TTL_SEC`,
`BOOK_CACHE_TTL_SEC`, `SCAN_FRESH_MIN_AGE_SEC`, and `EVENT_INFO_TTL_SEC`.

On Helsinki, Redis is the optional shared tier. It persists public market
metadata and the rewards overlay across a detector restart and lets future
detector processes share the same short-lived cache. It has no external port.
If Redis is unavailable, the bot logs one warning and falls back to the local
cache plus public API; it is never a single point of failure.

Orderbooks are deliberately not restored from Redis: after a process restart,
the first scan takes a new batched book snapshot before it calculates or shows
live competition. The cache is never a source of truth for trading.

Every public REST request also passes through one process-wide token bucket
(`API_MAX_REQUESTS_PER_SEC=6`, burst `API_BURST_REQUESTS=12` by default).
On an HTTP 429 the bucket observes `Retry-After` and pauses new REST work for
that period (capped at 60 seconds). This is intentionally separate from the
active-farm WebSocket path. Diagnostics expose request count, limiter waits,
wait seconds, and received 429s without adding noise to the Telegram UI.

## Active Phase 2 farm

The parent profitability monitor uses detector ratings to request stops. The worker verifies order placement, repricing, cancellation and fills through its own live path. It uses the authenticated User WebSocket, Market
WebSocket (including `tick_size_change`), heartbeat, and authoritative REST
reconciliation.  If that live path is unavailable or contradictory, it stops
fail-closed.

## Calibration history

The existing SQLite `scan_log` is the research record for the rating model. It
keeps the top rated markets at `LOG_INTERVAL_SEC` (one hour by default), with
the formula version, pool, competition, estimated daily payout, price, volume,
and reward budget.  It now also records:

- measured book spread and book state;
- market-metadata cache age;
- orderbook cache age.

This lets a later calibration compare estimates with observed sessions without
silently treating a stale book as a live observation.  Retention is controlled
by `LOG_RETENTION_DAYS` (30 days by default).

For an active owner farm, `phase2_reward_observations` adds authenticated,
read-only observations at start, every five minutes, and after the farm ends:
Polymarket's real-time `earning_percentage` and the day-scoped confirmed
earnings for that condition. These observations never influence an open order
or stop a farm. The Telegram Phase 2 panel exposes them through one compact
`Farm stats` action rather than adding background notifications.

## Next stages

1. Persist Phase 2 session outcome rows: observed reward earnings, filled
   quantity, fees, inventory exposure, and estimate-vs-actual error.  Rating
   constants remain versioned and are changed only after an explicit review;
   the live strategy never self-tunes.
2. Add operational cache metrics (hit/miss, source latency, stale fallback)
   and an admin-only status view.
