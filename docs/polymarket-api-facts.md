# Polymarket API — Verified Facts for LP Radar

Verified by reading docs.polymarket.com via MCP on 2026-06-19.
Use this as the authoritative reference for all API work in this project.

---

## LP Rewards — Scoring Formula

Confirmed (matches CLAUDE.md):

- Score: `S(v, s) = ((v - s) / v)² × b`
  - `v` = market max_spread (cents)
  - `s` = your order's spread from the adjusted midpoint
  - `b` = in-game multiplier
- Two-sided liquidity multiplier `c = 3.0` (applies to all markets).
- At extreme prices (`< 0.10` or `> 0.90`) two-sided is **mandatory** — one-sided scores 0.
- Book sampled **10,080 times/epoch** (once per minute, 7-day epoch).
- Rewards paid daily at **00:00 UTC**, pro-rata by share of total epoch score.
- **Minimum payout: $1/day** — earnings below this threshold are not paid out.
  **Implemented (2026-06-20):** `scanner.payout_gate()` ramps the rating from 0
  (at/under `MIN_PAYOUT_PER_DAY`) to 1 (at `PAYOUT_FULL_MULT × floor`), so a
  market whose realistic `est_daily` won't clear $1 scores ~0 and sinks. A
  per-user `min_expected_payout` filter ($/day) hard-drops them on request.

### New detail (not in CLAUDE.md):

**`oas` — minimum order age (seconds).** Field on `GET /clob-markets/{condition_id}`.
An order only starts scoring after it has been live on the book for `oas` seconds.
Critical for PAID phase: placing and immediately cancelling an order earns nothing.

---

## Rewards Pool — Native vs Sponsored

`/sampling-markets` returns `rewards.rates[].rewards_daily_rate` which is **only the native (Polymarket) portion** of the pool.

`/rewards/markets/current` returns three separate fields:

| Field | Meaning |
|---|---|
| `native_daily_rate` | Polymarket's own contribution |
| `sponsored_daily_rate` | External sponsor contribution |
| `total_daily_rate` | **What the LP actually earns** (native + sponsored) |
| `sponsors_count` | How many sponsors are active |

**Impact:** For sponsored markets (e.g. World Cup), our `pool` from `/sampling-markets` understates the real reward. The `earning` component of the rating should use `total_daily_rate`.

**`volume_24hr` (2026-07-07):** parsed by `apply_rewards_overlay` onto `Market.volume_24hr` and consumed by `scanner.volume_quality` (sinks barely-traded markets — the zero-volume fake-S trap).

**`/rewards/markets/multi` pagination — VERIFIED (2026-07-07, droplet):**
- Both `/current` and `/multi` cursor-paginate via `next_cursor` (base64 of the offset), but page size differs: **`/current` = 500/page** (reward-only → ~14 pages, terminates), **`/multi` = 100/page** and is the **FULL market list** (non-reward included → tens of thousands of markets, does NOT terminate in a sane page budget). A `limit` param is **ignored** (always 100).
- ⇒ We do NOT paginate `/multi` whole. `_fetch_low_volume_overlay` fetches it **sorted by volume ascending** — working param is **`order_by=volume_24hr` + `ascending=true`** (NOT `order=`/`sort_by=`, those are ignored) — and **stops once a page's max volume clears `VOLUME_FULL_USD`** (above that the guard gives full credit regardless). So we cover the lowest-volume markets (the guard's targets) in a handful of pages. Side effect: `market_competitiveness` is populated only for low-volume markets (it's logged, not rated — acceptable).

**Open question:** Does `rewards_daily_rate` in `/sampling-markets` equal `native_daily_rate` or `total_daily_rate`? Needs empirical check on a live sponsored market.

**VERIFIED LIVE (2026-07-07, from the droplet):**
- `GET /rewards/markets/current` → **HTTP 200**, `{"data":[{condition_id, rewards_config[], rewards_max_spread, rewards_min_size, native_daily_rate, total_daily_rate}, …]}`. Confirms `native_daily_rate` / `total_daily_rate` field names (both == in current data → no active sponsors on those markets). **Lacks** `market_competitiveness` and `volume_24hr`.
- `GET /rewards/markets/multi` → **HTTP 200**, richer per-market: `condition_id, market_slug, question, market_competitiveness, rewards_config[], spread, tokens[], volume_24hr (e.g. 303.40), event_slug, one_day_price_change, end_date`. This is the source for **`market_competitiveness`** and **`volume_24hr`**. (Returns a broader set incl. non-reward markets, `rewards_config:[]`.)
- `GET /rewards/markets` → **HTTP 405** (wrong method).
- **Implemented:** `fetch_rewards_overlay` now fetches BOTH and merges by `condition_id` — pool from `/current`, competitiveness+volume from `/multi`. The overlay shape is no longer a guess.

---

## market_competitiveness Field

Field `market_competitiveness: number<double>` is present in responses from:
- `GET /rewards/markets/multi`
- `GET /rewards/markets/{condition_id}`
- `GET /rewards/user/markets`

This is Polymarket's own "Comp." column value. Description: "Competitiveness score of the market" — **no formula published**.

Our code computes competition as sum of resting share size within `max_spread` of the live midpoint (via `competition_in_zone()`). This may be a different metric. **Needs empirical comparison**: take several live markets, check our computed value vs `market_competitiveness` from the API.

---

## /rewards/markets/multi Endpoint

Rich endpoint that returns per-market rewards data in one call.

**Available fields:** `question`, `tokens+price`, `rewards_config`, `market_competitiveness`, `current spread`, `volume_24hr`, `one_day_price_change`, `end_date`

**Supports:**
- Sorting by: `competitiveness`, `rate_per_day`, `spread`, `volume_24hr`
- Filtering by: text, tags, price range, volume

**vs `/sampling-markets`:**
- ✅ Has `market_competitiveness`, `volume_24hr`
- ❌ No `tags[]`, no `end_date_iso` (has `end_date` instead)

Additional fields in `/rewards/markets/multi` and `/rewards/markets/{condition_id}`:
- `remaining_reward_amount` — how much budget remains (for fixed-budget programs)
- `total_days` — full duration of the reward program

---

## Rate Limits (Confirmed from Docs)

| Endpoint | Limit |
|---|---|
| `POST /books` (batch orderbook) | 500 req / 10s |
| `GET /book` (single) | 1500 req / 10s |
| `POST /order` | 5,000 burst / 120k per 10 min |
| `POST /orders` (batch) | 2,000 burst / 21k per 10 min |
| `DELETE /cancel-all` | 250 req / 10s |
| `GET /markets` (Gamma) | 300 req / 10s |
| Rewards endpoints | ~1,000 req / 10s (general CLOB limit) |

---

## Maker Rebates — Separate Program

Different from LP Rewards. Maker Rebates require actual fills (not just resting orders).
No reward zone requirement — just need to be the maker side of a trade.

| Category | Taker Fee Rate | Maker Rebate Share |
|---|---|---|
| Crypto | 7% | 20% |
| Sports | 3% | 25% |
| Finance / Politics / Tech | 4% | 25% |
| Economics / Culture / Weather / Other | 5% | 25% |
| **Geopolitics** | **0%** | **— (no rebate)** |

Formula: `fee_equivalent = C × feeRate × p × (1 - p)`, rebate proportional to maker's share.

**Geopolitics markets are fee-free and receive neither LP Rewards nor Maker Rebates.**
They should not appear in `/sampling-markets` (no rewards), but worth checking.

---

## Taker Rebate Program (from May 2026)

Seven tiers: Bronze → Silver → Gold → Platinum → Diamond → Ruby → Obsidian.
Cashback: 3% (Bronze) to 50% (Obsidian) on taker trades.
`Weighted Volume = size × (1 − price) × category_weight`

Relevant for PAID phase: if the bot occasionally takes liquidity, it may accumulate tier.

---

## Rewards Endpoints — Detector (Public, No Auth)

| Endpoint | Returns |
|---|---|
| `GET /rewards/markets/current` | All active reward configs with `native/sponsored/total_daily_rate` |
| `GET /rewards/markets/multi` | Rich per-market data incl. `market_competitiveness`, `volume_24hr` |
| `GET /rewards/markets/{condition_id}` | Single market rewards config + competitiveness |

---

## Rewards Endpoints — PAID Phase (Require CLOB L2 Auth)

| Endpoint | Returns |
|---|---|
| `GET /rewards/user` | Earnings per market for a specific day |
| `GET /rewards/user/total` | Total earnings for a day (by asset) |
| `GET /rewards/user/percentages` | `{condition_id → % of pool}` in real time |
| `GET /rewards/user/markets` | Everything: config + earnings + `earning_percentage` |
| `GET /order-scoring` | Is a specific order currently scoring? |

`/rewards/user/markets` accepts `no_competition=true` — Polymarket's own filter for "markets without competitors".

---

## WebSocket Channels (PAID Phase)

### Market channel
`wss://ws-subscriptions-clob.polymarket.com/ws/market`

| Event | Trigger |
|---|---|
| `book` | Snapshot on subscribe + after each trade |
| `price_change` | Every new order or cancellation (size "0" = level removed) |
| `best_bid_ask` | On best price change (requires `custom_feature_enabled: true`) |
| `tick_size_change` | **Critical:** when book reaches > 0.96 or < 0.04, tick changes and old orders are rejected |
| `new_market` / `market_resolved` | For auto-managing the active market pool |

Ping/Pong: client sends PING every 10s.

### User channel
`wss://ws-subscriptions-clob.polymarket.com/ws/user` (auth required)

Events: `trade` (MATCHED → MINED → CONFIRMED/FAILED), `order` (PLACEMENT/UPDATE/CANCELLATION).

### RTDS
`wss://ws-live-data.polymarket.com` — real-time equity/crypto prices.
For Crypto 15-min markets: Chainlink API (sponsored, free via Polymarket onboarding).

---

## Matching Engine Behavior (PAID Phase)

- **HTTP 425** = engine restarting. Retry with exponential backoff.
- After restart: **2-minute post-only mode** — only `postOnly: true` orders and cancellations accepted. Non-post-only orders → 503.
- **Cancel-only mode**: 503 on new orders, cancellations work.
- Maintenance announced in Telegram (Polymarket Trading APIs) and Discord (#trading-apis), ~2 days in advance.

---

## Neg-Risk Markets (PAID Phase)

`neg_risk: true` on `/sampling-markets` = multi-outcome market (e.g. "Who wins the election?").
When placing orders, must pass `neg_risk=True` — otherwise the wrong Exchange contract is used.

Our detector receives this field from `/sampling-markets` but doesn't use it. Must pass it through to the SDK in PAID phase.

---

## Contracts (PAID Phase — Polygon, chain_id = 137)

| Contract | Address |
|---|---|
| pUSD | `0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB` |
| CTF | `0x4D97DCd97eC945f40cF65F87097ACe5EA0476045` |
| CTF_EXCHANGE | `0xE111180000d2663C0091e4f400237545B87B996B` |
| NEG_RISK_EXCHANGE | `0xe2222d279d744050d28e00520010520000310F59` |
| CTF_COLLATERAL_ADAPTER | `0xAdA100Db00Ca00073811820692005400218FcE1f` |
| NEG_RISK_CTF_COLLATERAL_ADAPTER | `0xadA2005600Dec949baf300f4C6120000bDB6eAab` |
| LEGACY_NEG_RISK_ADAPTER (deprecated CLOB v1) | `0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296` |

As of 2026-07-16, pUSD-native split/merge/redeem calls must target the standard
or neg-risk CTF collateral adapter selected by the market's `neg_risk` flag. The
legacy adapter is retired for CLOB v2 and scheduled to stop accepting relayer calls
after 2026-07-17 00:00 UTC.

---

## Builder Program (Owner: winngamer)

- Profile already created (builder name: winngamer).
- Current tier: **Unverified** (100 relay txn/day limit).
- For PAID phase with real volume: apply for **Verified** (10k/day) at builder@polymarket.com.
- Builder code (bytes32) must be attached to every order — provides attribution and eligibility for weekly USDC grants.
- **Clarified (2026-07-08, live test-account walkthrough):** these Unverified/
  Verified tiers gate **relayer transaction throughput** (on-chain, gasless
  ops) for whoever owns that specific Builder Profile — they do NOT gate
  whether a Polymarket user can create their OWN Builder Profile + CLOB
  trading API keys. A brand-new account created a Builder Profile instantly
  (name + one click, no approval, no waiting) and immediately got a working
  CLOB API-keys flow (see `PAID_PHASE.md` §"Onboarding — confirmed live").
  So EACH bot user gets their own Builder Profile independently — this tier
  system is about *our* (winngamer's) relay throughput as bot operator, not a
  gate our users have to clear. Since bot users never call the relayer (no
  WALLET-batch ops — approvals/redeem are covered by the one-time onboarding
  flow + Polymarket's own "Auto-redeem wins" toggle), their individual relay
  tier is irrelevant to them in practice.

---

## World Cup 2026 — Active Incentive Program

Runs June 11 – July 19, 2026. Daily pools per match:

| Stage | Pre-match pool | Live pool | Total/day |
|---|---|---|---|
| Group stage | $2,139 | $3,971 | $6,110 |
| Quarter-finals | — | — | $26,975 |
| Final | — | — | $52,000 |

The ~$976/day figures in earlier CLAUDE.md notes were old group-stage numbers.

---

## Pages Not Yet Read (PAID Phase Priority)

| Page | Why It Matters |
|---|---|
| `/trading/deposit-wallets` | New recommended wallet type (POLY_1271) |
| `/trading/gasless` | Gasless transactions via Relayer (avoids POL gas costs) |
| `/trading/ctf/split`, `merge`, `redeem` | Core market-maker operations: pUSD → Yes+No tokens |
| `/trading/clients/l2` | Full L2 auth details for trading endpoints |
| `/trading/orders/cancel` | Order cancellation details |

---

## Implementation status (2026-06-20)

The detector now consumes these facts as follows:

- **`fetch_rewards_overlay()`** (`app/polymarket.py`) pulls `/rewards/markets`
  and overlays `total_daily_rate`, `market_competitiveness`, and
  `remaining_reward_amount` onto each `/sampling-markets` entry by
  `condition_id`. Best-effort: any failure → `{}` → native-pool behaviour
  unchanged. `apply_rewards_overlay()` is the pure merge helper (unit-tested).
- **`Market.effective_pool`** = `total_pool` (native + sponsored) when known,
  else native `pool`. The rating's `earning`/`efficiency`, the `min_lp_pool`
  filter, and the book-priority sort all use `effective_pool` now, so sponsored
  markets are no longer undervalued.
- **`api_competition` + `remaining_reward`** are logged to `scan_log` (two new
  columns) for the empirical comparison below. They do NOT yet feed the rating.
- **`neg_risk`** is captured from `/sampling-markets` (unused until PAID phase
  order routing).

✅ **VERIFIED LIVE (2026-07-07).** The overlay shapes were confirmed from the
droplet (see "VERIFIED LIVE" above): `/current` gives `native_daily_rate` /
`total_daily_rate`; `/multi` gives `market_competitiveness` + `volume_24hr`.
`fetch_rewards_overlay` now merges both. Field names match `apply_rewards_overlay`.
(`remaining_reward_amount` not seen on either — remains best-effort/None, harmless.)

## Open Questions

1. **`market_competitiveness` scale**: No formula documented. Now logged to
   `scan_log.api_competition` alongside our `competition` — after a few days of
   data, compare the two columns to learn the correlation/range, then decide
   whether to (a) calibrate the Mild/Medium/High/Intense thresholds against it
   or (b) use it directly as a competition source / fallback.

2. **`rewards_daily_rate` in `/sampling-markets`**: Is it native-only or total
   (native + sponsored)? Once the overlay is verified live, compare
   `pool` (sampling) vs `total_pool` (overlay) in `scan_log` on a sponsored
   market. If they're always equal, `/sampling-markets` already returns the
   total and `effective_pool` is a harmless no-op; if not, the overlay is doing
   real work.
