# PAID_PHASE_API_DETAILS.md

Detailed API facts pulled directly from **docs.polymarket.com** (full docs dump,
2026-06-20) — the gaps that `PAID_PHASE.md` was thin on. This is the
implementation reference for the Phase 2 quoter's real-time loop, rate limits,
order rules, scoring and error handling. Source page is cited at each section.

> Companion to `PAID_PHASE.md` (SDK setup, wallet, relayer, CTF, contracts) and
> `PAID_PHASE_FEASIBILITY.md` (go/no-go + risk). The original Option B assumed CLOB API
> keys alone were sufficient. See the signing correction in `PAID_PHASE.md`.

---

## 1. WebSocket — real-time loop (CRITICAL)

Source: `/market-data/websocket/overview`, `/.../market-channel`, `/.../user-channel`

### Endpoints

| Channel | URL | Auth |
|---|---|---|
| **Market** | `wss://ws-subscriptions-clob.polymarket.com/ws/market` | No |
| **User**   | `wss://ws-subscriptions-clob.polymarket.com/ws/user`   | Yes (L2) |
| Sports     | `wss://sports-api.polymarket.com/ws`                   | No |
| RTDS       | `wss://ws-live-data.polymarket.com`                    | Optional |

### Subscribe payloads

**Market** — subscribes by **asset/token id**:
```json
{ "assets_ids": ["<token_id_1>", "<token_id_2>"],
  "type": "market",
  "custom_feature_enabled": true }
```
`custom_feature_enabled: true` is REQUIRED to receive `best_bid_ask`,
`new_market`, and **`market_resolved`** events. Without it you won't see
resolutions over the socket.

**User** — subscribes by **condition id** (NOT token id), auth inline:
```json
{ "auth": { "apiKey": "...", "secret": "...", "passphrase": "..." },
  "markets": ["0x...condition_id"],
  "type": "user" }
```
> User channel is server-side only — never expose creds client-side.

**Dynamic (re)subscription without reconnecting:**
```json
{ "assets_ids": ["new_id"], "operation": "subscribe", "custom_feature_enabled": true }
{ "assets_ids": ["old_id"], "operation": "unsubscribe" }
```
(User channel uses `markets` instead of `assets_ids`.)

### Heartbeat / ping (socket-level — distinct from the REST order heartbeat!)

- Market & User channels: **client sends `PING` every 10s**, server replies `PONG`.
- If you don't ping within 10s → **connection closed**.
- (Sports channel is the opposite: server sends `ping` every 5s, you reply `pong`.)
- Connection also closes if you don't send a valid subscribe message right after connecting.

### Market channel events (each has `event_type`)

| event_type | When | Key fields |
|---|---|---|
| `book` | on subscribe + when a trade changes the book | `asset_id`, `market`, `bids[]`, `asks[]` (`{price,size}`), `timestamp`, `hash` |
| `price_change` | order placed/cancelled | `price_changes[]` each `{asset_id, price, size, side, best_bid, best_ask}`; **`size:"0"` = level removed** |
| `tick_size_change` ⚠️ | price crosses **>0.96 or <0.04** | `old_tick_size`, `new_tick_size`, `asset_id`, `market` |
| `last_trade_price` | maker/taker matched | `price`, `side`, `size`, `fee_rate_bps` |
| `best_bid_ask` * | best bid/ask moved | `best_bid`, `best_ask`, `spread` |
| `new_market` * | market created | full metadata incl. `order_price_min_tick_size`, `fees_enabled`, `fee_schedule` |
| `market_resolved` * | resolution | `winning_asset_id`, `winning_outcome` |

\* requires `custom_feature_enabled: true`.

### User channel events

| event_type | When | Key fields |
|---|---|---|
| `trade` | your order is in a trade | `status` (MATCHED→MINED→CONFIRMED, or RETRYING/FAILED), `maker_orders[]`, `price`, `size`, `side`, `outcome` |
| `order` | `PLACEMENT` / `UPDATE` (partial match) / `CANCELLATION` | `id`, `original_size`, `size_matched`, `price`, `side` |

Trade status machine: `MATCHED → MINED → CONFIRMED` (terminal ✓) with
`MATCHED → RETRYING → MINED` retries, or `→ FAILED` (terminal ✗). Only
**CONFIRMED** and **FAILED** are terminal.

---

## 2. Rate limits

Source: `/api-reference/rate-limits` — enforced by Cloudflare; over-limit requests
are **throttled (queued/delayed)**, and order endpoints return **HTTP 429** with
exponential-backoff expected. Sliding windows.

**CLOB trading (burst / sustained):**

| Endpoint | Burst | Sustained |
|---|---|---|
| `POST /order` | 5,000 / 10s | 120,000 / 10min |
| `DELETE /order` | 5,000 / 10s | 120,000 / 10min |
| `POST /orders` (batch) | 2,000 / 10s | 21,000 / 10min |
| `DELETE /orders` | 2,000 / 10s | 15,000 / 10min |
| `DELETE /cancel-all` | 250 / 10s | 6,000 / 10min |
| `DELETE /cancel-market-orders` | 1,500 / 10s | 21,000 / 10min |

**CLOB market data:** `/book` 1,500/10s, `/books` 500/10s, `/midpoint` 1,500/10s,
`/midpoints` 500/10s, `/price` 1,500/10s, tick size 200/10s.
**Balance allowance:** GET 200/10s, UPDATE 50/10s. **API key endpoints:** 100/10s.
**Relayer `/submit`: 25 / 1 min** (this is the tight one for wallet/CTF ops).

> Our detector load (Gamma `/markets` 300/10s, CLOB `/books` 500/10s) is far under
> limits. The quoter is too, unless we cancel-and-replace aggressively.

---

## 3. Tick size & order validity

Source: `/market-makers/trading`, `/concepts/order-lifecycle`, error-codes

- Tick sizes are one of **`0.1` / `0.01` / `0.001` / `0.0001`**. Fetch per token
  with `client.get_tick_size(token_id)` before quoting.
- `tick_size_change` fires when price crosses **>0.96 or <0.04** (e.g. 0.01→0.001).
  Orders not on the new grid are rejected → cancel market orders, refetch tick,
  re-post.
- Order price must align to tick size else: `Price (...) breaks minimum tick size rule`.
- Order size below market min → `Size (...) lower than the minimum`.
- **maxOrderSize = balance − Σ(openOrderSize − filledAmount)** — open orders
  reserve balance.

### Order types (confirm GTC for LP)

| Type | Behaviour | LP use |
|---|---|---|
| **GTC** | rests until filled/cancelled | **default for reward quoting** |
| **GTD** | auto-expires at a timestamp (`expiration` field, unix secs) | expire quotes before close/resolution |
| FOK | fill-all-or-cancel | inventory rebalance only |
| FAK | fill-available-cancel-rest | inventory rebalance only |

- **Post-Only** (`postOnly: true`): order is rejected if it would cross the book
  (`invalid post-only order: order crosses book`). **Guarantees maker status** —
  worth using for reward quotes so we never accidentally take.
- "Market orders" are just immediately-marketable limit orders.
- **Taker delay:** some crypto/finance up/down markets hold a marketable order
  250ms before matching; during the hold it can't be cancelled. Detect with
  `GET /clob-markets/{condition_id}` → `itode: true`.

---

## 4. LP reward scoring — full methodology

Source: `/market-makers/liquidity-rewards` (this supersedes the summary in CLAUDE.md)

- Rewards paid **daily at 00:00 UTC**, pro-rata. **Min payout $1** — below it you
  get $0 (this is the floor our `payout_gate` models — confirmed).
- Order score: **S(v,s) = ((v−s)/v)² · b**, where `v` = max spread from midpoint
  (cents), `s` = spread from the **size-cutoff-adjusted midpoint** (note: adjusted,
  not raw mid), `b` = in-game multiplier.
- `c = 3.0` scaling factor on all markets (two-sided vs single-sided).
- Per sample, two side-scores `Q_one`, `Q_two` are computed from your bid/ask
  sizes × S(...). Then:
  - midpoint in **[0.10, 0.90]**: `Q_min = max( min(Q_one,Q_two), max(Q_one/c, Q_two/c) )`
    → single-sided still scores, at 1/3 rate.
  - midpoint in **[0,0.10) or (0.90,1]**: `Q_min = min(Q_one, Q_two)`
    → **two-sided mandatory**, single-sided scores zero.
- Sampled **once/minute at a random instant**, **10,080 samples/epoch** (1 week).
  Per-sample score normalised across makers, summed over the epoch, normalised
  again, × market reward pool = your payout.
- `min_incentive_size` and `max_incentive_spread` come inline on the market object
  (we already read `rewards.min_size` / `rewards.max_spread`).

> Implication for the quoter: stay two-sided always (mandatory at extremes),
> quote as tight to the adjusted midpoint as the tick allows (quadratic gain),
> and keep orders resting (the `b` multiplier rewards age — don't churn).

---

## 5. Error codes & restart handling (for the risk manager)

Source: `/resources/error-codes`, `/trading/matching-engine`

### Transient (retry with exponential backoff)
- **429 Too Many Requests** — rate limited.
- **425 Too Early** — matching engine **restarting**. Retry 1s→2s→…→30s cap.
- **500** `there are no matching orders` / rounding / discrepancy — transient.
- **503** `Trading is currently cancel-only` — only cancels accepted; don't post.
- **503** `post-only mode` (`code: "post_only_mode"`, `retry_after_seconds`, also
  `Retry-After` header) — post new orders only with `postOnly: true`.

### Terminal (do NOT blind-retry — fix the order)
- 400 `invalid post-only order: order crosses book` — reprice.
- 400 `breaks minimum tick size rule` — round to tick.
- 400 `Size (...) lower than the minimum` — raise size.
- 400 `not enough balance / allowance` — fund / approve, check `GET /balance-allowance`.
- 400 `invalid expiration` — fix GTD timestamp.
- 400 banned / closed-only / cancel-only address.

### Matching-engine restarts (must handle for 24/7)
- All order endpoints return **425** during a restart window.
- **After every restart → post-only mode for 2 minutes** (cancels + `postOnly:true`
  only). Plan the quoter to re-post as post-only during that window.
- Restarts are pre-announced (~2 days notice) on Polymarket's **Telegram
  `t.me/polytradingapis`** and Discord `#trading-apis`. Worth subscribing.

### REST order heartbeat (separate from the WS ping!)
`POST /heartbeats` (L2). **If not sent regularly, ALL open orders are
auto-cancelled** — the dead-man's switch for an unresponsive bot. (The WS `PING`
in §1 keeps the socket alive; this REST call keeps the *orders* alive. Two
different mechanisms — the quoter loop must do both.)

### Order scoring check
`GET /order-scoring?orderId=...` — true if: live on a rewards-eligible market +
meets min size + within valid spread + lived the required duration. Sanity-check
that a placed quote is actually earning.

---

## 6. State endpoints for the risk manager

Source: `/market-makers/trading`, `/api-reference/core/*`, balance-allowance

- **Open orders:** `client.get_orders(OpenOrderParams(market=..., asset_id=...))`
  / `GET /data/orders`.
- **Single order:** `client.get_order(order_id)`.
- **Positions / inventory (YES vs NO per market):** Data API
  `GET /positions` (`data-api.polymarket.com`, 150 req/10s) and core endpoints
  `get-current-positions-for-a-user`, `get-positions-for-a-market`.
- **Buying power / allowance on the deposit wallet:** `GET /balance-allowance`
  (sync with `updateBalanceAllowance(asset_type=COLLATERAL)`, `signature_type=3`).
- **Rewards (for /rewards, /pnl):** `/rewards/user` (earnings by date),
  `/rewards/user/percentages`, `/rewards/user/total`, `/rewards/user/markets`.

---

## 7. Approvals / onboarding — historical evidence for Option B (superseded)

Source: `/trading/deposit-wallets`

- **"For newly-created polymarket.com accounts using the deposit wallet flow, a
  deposit wallet is automatically deployed for you."** → a user who made API keys
  on the site already has their wallet deployed.
- Approvals must be made **FROM the deposit wallet** (not the EOA), via a relayer
  `WALLET` batch (ERC-20 for pUSD, ERC-1155 `setApprovalForAll` for CTF). For the
  **polymarket.com onboarding flow this is handled by the site** — our bot, given
  the user's API keys, does NOT deploy or approve anything.
- (Only relevant to us if we ever did SDK-direct onboarding, which we won't —
  users self-onboard. Confirms the key model: nothing on our server but L2 keys.)
- After funding/approval, CLOB balances are synced via
  `updateBalanceAllowance(asset_type=COLLATERAL)` with `signature_type=3`.

---

## Net effect on our plan

- **No blockers surfaced.** Everything needed for the quoter's real-time loop is
  now documented: WS URLs + schemas, dual heartbeat (WS PING 10s + REST
  `/heartbeats`), rate limits (we're far under), tick grid, full scoring math,
  error taxonomy with retry/terminal split, and restart/post-only handling.
- **New must-dos for the quoter (weren't in PAID_PHASE.md):**
  1. Two heartbeats, not one (WS ping 10s **and** REST `/heartbeats`).
  2. Handle **425 + 2-min post-only mode** after engine restarts (re-post as
     `postOnly:true`).
  3. Use **`postOnly: true`** for reward quotes to guarantee maker status.
  4. Score from the **size-cutoff-adjusted midpoint**, not the raw midpoint.
  5. Subscribe `custom_feature_enabled:true` to get `market_resolved`.
- Owner decisions unchanged: start capital + risk limits.
