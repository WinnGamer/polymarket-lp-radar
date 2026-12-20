# PHASE2_BUILD_PLAN.md — Step-by-step plan for Phase 2 (auto-quoter) and Phase 3 (AI)

> **Historical planning document.** Owner-only LP auto-farming is implemented. See the [current status](../../README.md#status) and [owner pilot record](../phase2-owner-pilot-2026-07-18.md) for the running design. Earlier checklists and Option B assumptions predate the current signer.

Implementation sequence once the owner approves Phase 2. This plan draws
strictly on the imported Polymarket documentation. Each item cites its
source. Anything the docs leave unanswered is marked **SPIKE** for
verification against the live API before main development begins.

Sources in this repository
- `PAID_PHASE.md` — SDK, wallet, relayer, CTF, contracts and keys.
- `PAID_PHASE_API_DETAILS.md` — WS channels, rate limits, tick grid, scoring,
  error taxonomy, engine restarts and dual heartbeat (docs.polymarket.com snapshot).
- `PAID_PHASE_FEASIBILITY.md` — verdict, risks and recommended path.
- `docs/polymarket-api-facts.md` — reward endpoint formats verified live.
- `PLAN.md` §4 (architecture), §7 (quoter pseudocode), §9 (keys, historical Option B).

---

## Non-negotiable principles

> **SECURITY CORRECTION 2026-07-16** — the earlier claim that L2
> `key/secret/passphrase` can create orders without a signer was wrong.
> L2 credentials sign the HTTP request. Each order separately requires an
> EIP-712/POLY_1271 signature from an owner or session signer. Until a safe
> session signer is verified, user `/wallet` and multi-user auto-quoting
> remain blocked. Only an owner test on a separate low-balance wallet has begun.

1. **Leave the Phase 1 detector intact.** Run the quoter separately and
   preserve read-only paths (FEASIBILITY, Low risk, existing modularity).
2. **Owner-only spike** with a separate test signer, L2 credentials, hard
   capital cap and dry run by default. The server never accepts user private
   keys. Production requires a scoped session or remote signer after a
   separate live spike and verification of permissions and revocation.
3. **Capital safety sequence** — paper trading → one market at min_size → risk manager
   → multiple markets (FEASIBILITY, Recommended path). Never skip steps.
4. **Keep heavy work off the heartbeat loop.** Apply the Phase 1 lesson
   (concurrent_updates and moving overlay work outside the refresh lock).
   Isolate and prioritize heartbeat tasks (PAID_PHASE §Heartbeat).

---

## Decision ownership

- **Owner only (required before coding)** — starting capital, risk limits,
  explicit acceptance of economic risk (initial tests may lose money by
  design), later the monetization model and a legal disclaimer before
  paid launch.
- **Developer tasks (resolve with code and tests, no owner action)** —
  all Stage A spikes (S2 funder, S3 heartbeat interval, S4 oas), multi-user
  architecture, negative risk (skip neg-risk markets in early phases),
  handling fills and disabled keys.
- **Previously decided or confirmed** — key model and onboarding (S1, live UI),
  direct funding of ONE Polymarket balance (Deposit → Card/crypto),
  a user-defined budget per account and quotes at `min_size`.

## Stage 0 — Owner decisions required before development

From PAID_PHASE §Open questions and FEASIBILITY §Blockers
- [ ] **Starting capital** (the document recommends an amount the owner can afford to lose entirely).
- [ ] **Risk limits** for capital per market, total exposure, stop-loss and kill switch conditions.
- [ ] **Risk acceptance** — explicit agreement that early tests may lose money by design.
- [ ] **Later, monetization** and a **legal disclaimer** before paid launch.

## Stage A — Live API spikes (3–5 days, required for architecture decisions)

Run small, disposable scripts and checks before building the main system.
Each addresses an assumption that could invalidate the design. **Developers
own these checks** and resolve them through code and tests while building
the quoter. The owner only makes the Stage 0 decisions.

- [ ] **S1 (CRITICAL, REOPENED 2026-07-16). Order signing.** The UI check on
  2026-07-08 only proved L2/Builder credential creation. Signing new orders
  without a signer remains unsupported. The current official
  `py-clob-client-v2` requires a signer both for L2 client initialization and
  `create_order`. Deposit Wallet docs require an owner or session signer.
  Next, verify owner-only `auth` → minimal `live` post-only + cancel, then
  run a separate session signer spike checking scope and revocation. The
  following **incorrect historical reasoning** remains for audit purposes only.
  We completed onboarding on a fresh test account
  (Settings → Builders → Create Builder Profile → “Enable Trading” dialog).
  The dialog explicitly shows **three one-time steps**, each with its own
  wallet signature. **Deploy Wallet** deploys the wallet → **Enable Trading** — “**Sign
  a message to generate your API keys**” (one signature generating
  L2 key/secret/passphrase) → **Approve Tokens** (WALLET batch approval for
  ALL markets at once because ERC-1155
  `setApprovalForAll` covers the shared CTF contract). Users perform all three
  in their own wallets. No key reaches our server. Only then does the button
  for obtaining key/secret/passphrase become available. We took this to confirm
  Option B, assuming the SDK example with `key=PRIVATE_KEY` applied only to
  the “Enable Trading” key derivation step and was unnecessary for subsequent
  order placement. See `PAID_PHASE.md` §“Onboarding —
  confirmed live”. We did not need to contact the developers.
- [ ] **S2 (developer spike). Is a `funder` address necessary?**
  On 2026-07-08 the owner confirmed users have **one** Polymarket balance
  funded directly (Deposit → Card/crypto, instant). Users see one account
  without having to manage three addresses. The technical question is whether
  `py-clob-client-v2` needs explicit `funder=deposit_wallet` or **derives it** from
  API keys or the linked account. Initialize `ClobClient` with `ApiCreds` only
  (no explicit funder) and try `create_and_post_order`. If a funder is
  required, obtain it from `GET /balance-allowance` or the associated account
  address without asking users, who see a single balance. No owner action
  is required.
- [ ] **S3. REST heartbeat interval.** PAID_PHASE §Heartbeat gives ~5 seconds
  as a safe upper bound pending confirmation. Verify the actual window with
  `POST /heartbeats` (place an order, stop sending, measure time to cancellation).
- [ ] **S4. `oas` on target markets.** Read `GET /clob-markets/{condition_id}` →
  `oas` (minimum order age) and `itode` (taker delay) (API_DETAILS §3,
  api-facts §oas). Collect real values for daily Up/Down markets.

## Stage B — Foundations (~1 week, alongside Stage A)

- [ ] **B1. Secret storage.** Credentials table with Fernet encryption and key in
  the droplet's `.env` (PLAN §9, encrypted and never logged). Never include
  credentials in logs, scan_log or backups.

  **2026-07-18 update** — the owner selected a hosted time-limited session signer
  for a beta starting with the owner's account and explicitly accepted temporary custody.
  Implemented `phase2_session_signers` schema v6, a Fernet vault with a separate
  master key, on-chain TTL/revocation and a balance cap. Generate the private
  session key inside Helsinki and store only ciphertext. Never accept the key
  in Telegram messages. Multi-user rollout remains closed.
- [ ] **B2. `/wallet` bot onboarding.** Give users the exact flow verified in
  the live UI (S1 and `PAID_PHASE.md` §Onboarding). (1) Settings
  → Builders → Create Builder Profile (any name). (2) API keys → Create New →
  complete “Enable Trading” (Deploy Wallet → Enable Trading signature →
  Approve Tokens, three one-time wallet signatures). (3) Copy
  **apiKey / secret / passphrase** (exact field names verified in the live
  “View API Details” dialog on 2026-07-08) into the bot. (4) Recommend
  enabling Settings → Trading → **Auto-redeem wins** (one-time toggle,
  then wins redeem automatically without the bot). Users enter ONLY those three
  fields. The bot obtains the `funder` address if the SDK requires it, without
  asking users (S2). Validate with a test L2 request
  (`GET /balance-allowance`, API_DETAILS §6). Explain that users must NEVER
  enter their private keys into the bot. Only enter the dialog's output
  (PAID_PHASE §Key model).
  **Two confirmed UX requirements from View API Details**
  (1) The secret/passphrase appear ONCE (“you won't be able to see them
  again”). Tell users to copy all three immediately. If lost, use Create New.
  (2) Polymarket can disable a compromised key (see `Status`).
  On authentication failure, cancel the user's orders, pause and notify
  the user (E5). Avoid repeated error messages.
- [ ] **B3. PostgreSQL.** Separate Compose container (PLAN §5, SQLite →
  Postgres for Phase 2). Tables include users-creds, orders, fills, positions,
  quoter_log. Leave detector SQLite intact or migrate separately later.
- [ ] **B4. Quoter process scaffold.** Separate service in docker-compose
  (PLAN §4G, “api + bot + scanner + quoter + postgres”) with its own health
  check following the Phase 1 heartbeat file pattern (DEPLOY.md §5).

## Stage C — Paper-trading quoter (~1.5–2.5 weeks, zero capital)

FEASIBILITY, Recommended path, step 1. Run all logic against the live book without real orders.

- [x] **C1. WS Market channel client.** URL and subscription from API_DETAILS §1.
  `wss://ws-subscriptions-clob.polymarket.com/ws/market`, subscribe by
  `assets_ids` with **`custom_feature_enabled: true`** to receive
  `market_resolved`. PING every 10 seconds. Resubscribe on reconnect.
- [ ] **C2. Adjusted midpoint.** Scoring uses the **size-cutoff-adjusted
  midpoint** (API_DETAILS §4). Ignore dust levels below the size cutoff
  when calculating mid (PLAN §7 pseudocode). Determine the exact cutoff
  from the live book in a small C2 spike.
- [ ] **C3. Quoting logic.** Two-sided GTC within `max_spread`.
  `target_spread` is the primary lever (PLAN §7). Documented rules
  - Tighter quotes earn quadratically more points (S(v,s) = ((v−s)/v)²·b).
  - At mid in [0.10, 0.90], one side scores one third. Outside this range
    two-sided liquidity is REQUIRED (API_DETAILS §4).
  - **Avoid order churn.** The `b` multiplier increases with age and `oas`
    resets on replacement (PAID_PHASE §oas, reposition only if spread exceeds
    max_spread).
- [ ] **C3a. Fill handling is essential.** When a fill reduces resting size
  below `min_size` on one side, that side stops scoring. In [0.10,0.90]
  the remaining side earns one third, and at extremes it earns zero.
  You also acquire a **position** (inventory). The bot must
  1. **Restore two-sided quotes** by replenishing the filled side to
     ≥`min_size`. If your bid fills (you buy Yes), placing an ask to sell
     those same shares can restore two-sided liquidity and reduce inventory
     in one natural market-making cycle.
  2. **Account for two pitfalls.** (a) A new order resets `oas` and earns
     nothing until it reaches that age. (b) A fill often signals an adverse
     move (informed flow). Sometimes it is better to withdraw
     (pull on signal, **E3a** own-fill counter below) than keep replacing
     orders into a series of fills.
  Calibrate withdrawal, replacement and shift thresholds using paper data
  (C5) and the risk manager (E2/E3a). In paper mode simulate each fill,
  model the response and log it. Live fills come from the User channel
  (D6). Paper fills are simulated from the order book.
- [ ] **C4. Paper execution.** Record hypothetical orders in quoter_log,
  simulate scoring with the §4 formula and compare with live `GET /order-scoring`
  logic (live + min_size + within spread + survived oas).
- [ ] **C5. Exit metric.** Run for a week and compare hypothetical scores and
  estimated payouts against detector forecasts before entering Stage D.

## Stage D — Minimal live trading on one market with small amounts (~1–1.5 weeks)

FEASIBILITY, Recommended path, step 2. Test the mechanics with real funds. Profit is outside the scope of this test.

First owner-only LP test parameters (2026-07-16). Immediately before launch,
select the highest-rated eligible `min_size = 20` market after risk checks.
Limit each order to 20 shares on one market. Near 0.50, one order costs
~$10 and a two-sided pair ~$20. The old $5 spike cap could not qualify
and was replaced by a hard $20 working capital cap.
The selected Apple market belongs to a `negRisk=true` event. Require
explicit `--neg-risk`, reread metadata by token ID and stop on any
mismatch. Pass `PartialCreateOrderOptions(neg_risk=True)`
explicitly to the order builder.
Before any live order, the spike checks the official
`GET https://polymarket.com/api/geoblock` endpoint and proceeds only with
explicit `blocked=false`. The Phase 1 detector can run in any region.
The signer/order executor must run in a permitted jurisdiction for the owner.
Owner-only mechanical spike (2026-07-16, Finland). CLOB accepted a post-only BUY
`20 @ 0.53`. No fill, balance unchanged at 26 pUSD. First cancel revealed SDK V2
requires `cancel_order(OrderPayload(orderID=...))` instead of a string. Emergency
`cancel_all()` left 0 open orders. We fixed the wrapper and regression test.
Every live spike retains `cancel_all()` as a last resort.
Typed cancellation succeeded on retry. The two-sided scoring spike then placed
post-only BUY YES `20 @ 0.53` and BUY NO `20 @ 0.46` ($19.80 total), sent
heartbeats every 5 seconds and observed `scoring=true` for both orders after
40 seconds. No fills. Batch cancellation left 0 open orders and 26 pUSD.

- [ ] **D1. Order client.** `create_and_post_order` with GTC + **`postOnly:true`**
  (maker guarantee, API_DETAILS §3) + `builder_code` (bytes32, native V2 field,
  ALWAYS included, PAID_PHASE §Placing). Call `get_tick_size(token_id)` before
  placement and align prices to the tick grid.
- [ ] **D2. Dual heartbeat.** TWO mechanisms (PAID_PHASE §Heartbeat, API_DETAILS
  §5). WS `PING` every 10s for the socket and REST `POST /heartbeats` for orders at the S3 interval.
  Use separate high-priority tasks isolated from heavy work.
- [ ] **D3. Error taxonomy.** Follow API_DETAILS §5. Transient errors
  (429 backoff, **425 = engine restart** retry 1s→30s, 503 cancel-only /
  post-only) vs terminal (crosses book → reprice; tick rule → round; size min →
  raise, balance/allowance → sync). **Two minutes of post-only mode after restart**.
  Repost only with postOnly:true.
- [ ] **D4. `tick_size_change` handler.** On crossing 0.04/0.96 the exchange rejects
  old orders. Call cancel_market_orders, refetch the tick and repost (PAID_PHASE
  §tick_size_change).
- [ ] **D5. `market_resolved` handler.** Immediately cancel all resting orders
  for the market (PAID_PHASE §Resolution). Users redeem manually (Option B).
- [ ] **D6. User-channel WS.** Subscribe by condition_id with L2 auth (API_DETAILS
  §1). Use `order`/`trade` events (MATCHED→MINED→CONFIRMED/FAILED, only
  CONFIRMED/FAILED are terminal) to track fills and positions in Postgres.
- [ ] **D7. `/panic` kill switch.** Call `cancel_all()` and stop the loop (PLAN §6).
  Stop automatically if heartbeats cannot be sent.
- [ ] **D8. Run one market for 24 hours** at min_size. Measure actual rewards,
  fill losses and fees before Stage E or scaling. FEASIBILITY suggests daily
  Up/Down (Reward=1, pennies at stake) as a low-cost sandbox for testing.
  As the owner noted, Up/Down markets are volatile (adverse selection),
  so this is strictly a mechanics test. Another quiet, low-competition market
  with a small pool is acceptable. Choose a market with very little to lose.
  Up/Down is optional.

## Stage E — Risk Manager (before any scaling)

FEASIBILITY, Recommended path, step 3 warns that adverse selection can quietly drain capital without it.

- [ ] **E1. Limits.** Apply Stage 0 caps on capital per market and total exposure.
  Check before each placement (maxOrderSize = balance − open order reserves,
  API_DETAILS §3).
- [ ] **E2. Inventory rebalancing.** On YES/NO imbalance, shift quotes to encourage
  offsetting fills (PLAN §4B). Use Data API `GET /positions` and the User channel.
- [ ] **E3. Pull on signal.** Withdraw quotes preemptively on a volume spike
  or a large order in the book (PLAN §4B). Matching is atomic, so withdrawal
  must precede an incoming taker order.
- [ ] **E3a. Cooldown based on our own fill count (owner decision,
  2026-07-11).** E3 responds to external book signals. One-sided exposure
  can also grow without any external signal if bids keep filling in chunks
  without an offsetting ask fill. The typical sequence is a fill, immediate
  replenishment to `min_size` by C3a, another fill and another replacement,
  repeated 5–10 times as inventory grows. This separate trigger monitors
  OUR OWN fill history independently of the book.
  - Track `same_side_fill_streak` per market. Count consecutive fills on
    one side (e.g. bid) without any intervening fill on the opposite side
    (ask). An opposite-side fill resets the counter to 0.
  - **Owner threshold — `streak ≥ 3` within a rolling `10-minute` window.**
  - **Response** — suspend immediate replenishment of the filled side
    under C3a. Withdraw all quotes from this market for a
    **`15–30 minute` cooldown** (owner range, calibrate the exact duration
    in C5 paper trading alongside other risk thresholds). Then reassess
    the market from scratch. Measure competition and mid again because
    conditions may have changed during the cooldown.
  - Counters and cooldowns apply **per market**. A streak in one market
    must leave other markets running.
  - Share C3a's implementation and fill stream (User-channel WS, or book
    simulation in paper mode).
- [ ] **E4. Stop-loss / daily loss cap** (Stage 0 threshold) → automatic `/panic`.
- [ ] **E5. Rejected or disabled user key.** Polymarket may disable a leaked
  CLOB key (confirmed in the dialog, see `Status`). Keys may also expire
  or be revoked by users. Catch L2 authentication failures, cancel the
  user's orders (`cancel_all` with their credentials), pause their quoter
  and send Telegram instructions for replacing keys via `/wallet`.
  Avoid repeated retries with a dead key.

## Stage F — Earnings dashboard (after D+E stabilize)

PLAN §6.1 — ship with auto-farming (owner decision).
- [ ] `/rewards` (history), `/earnings` (live daily totals by market + pool share),
  `/pnl` (net = rewards − fill losses − fees), `/positions`.
  Endpoints include `/rewards/user`, `/rewards/user/markets`, `/rewards/user/total`,
  `/rewards/user/percentages` (PAID_PHASE §Rewards endpoints; L2 auth).
- [ ] **Monetization and billing** only once auto-farming is stable (owner
  decision, PLAN §Phase 1.5). Stars / crypto / Stripe remains open (§11).

## Stage G — Phase 3 with multiple markets and AI Advisor

- [ ] **G1. Multiple markets.** Allocate capital across detector-ranked markets
  and enforce Stage E limits in aggregate. Update the market pool with `new_market` /
  `market_resolved` events (API_DETAILS §1).
- [ ] **G2. AI Advisor.** `/aikey` (B1 encryption), `/advice`, `/fair` using
  the PLAN §4C prompt template (structured `FAIR:`/`CONFIDENCE:` output
  and a disclaimer that users are responsible for relying on their model's opinion).
- [ ] **G3. Adaptive target_spread** based on accumulated quoter_log statistics
  (which spread yields the best net result after fills).

---

## Target process architecture (PLAN §4G)

```
docker-compose:
  bot        — Telegram UI (Phase 1 + /wallet, /farm, /panic, dashboards)
  scanner    — existing read-only Phase 1 detector
  quoter     — Stage C/D/E loop with WS channels, placement/cancellation and risk manager
  postgres   — encrypted credentials, orders, fills, positions, quoter_log
```
- bot ↔ quoter commands via a Postgres job table or local API
  (FastAPI per PLAN §5). Decide in B4. A table is the simplest working solution.
- Each service gets a heartbeat file and health check (DEPLOY.md §5).
  Extend the watchdog to cover both.

## Rate limit budget (API_DETAILS §2, well below limits)

| Our load | Limit |
|---|---|
| A few placements/cancellations per minute per market (avoid churn, §oas) | POST /order 5,000/10s |
| Detector /books batch, 1–2 requests per cycle | 500/10s |
| No relayer in the loop (Option B) | 25/min, irrelevant |

## Explicit exclusions to prevent scope creep

- Leave private keys and redemption, merging and splitting to users
  (PAID_PHASE §Key model, §CTF, outside the farming loop).
- Users onboard wallets on polymarket.com without SDK onboarding (API_DETAILS §7,
  the site deploys the wallet and grants approvals).
- Skip Geopolitics (feesEnabled=false → no LP rewards, PAID_PHASE §Fees).
- Skip neg-risk markets early (separate NEG_RISK_EXCHANGE contract and
  approval concerns). Revisit in Stage G after Stages D/E stabilize.
- Avoid cancel-and-replace on every midpoint tick (resets oas/b, §oas).

## Stage C implementation checkpoint (2026-07-16)

`phase2/quoter.py` is the first owner-only paper quoter. It is strictly read-only,
never reads signer/CLOB secrets and has no live mode. It supports one market,
two BUY sides (YES/NO), hard caps of 20 shares / $20, condition/token/outcome checks,
two reward metadata sources, `neg_risk`, tick, post-only and reward-zone checks,
a `PLACE/HOLD/REPLACE` paper state machine, age preservation until `moas`, JSONL
logging and a heartbeat file. The midpoint is a conservative paper approximation.
Ignore top dust levels smaller than `rewards.min_size`. Polymarket does not publish
its exact internal size cutoff, so compare empirically against `/order-scoring`
before enabling live automatic repricing.

A three-cycle paper run on the live Claude market produced the expected
`PLACE → HOLD → HOLD`, $19.80 in capital and `would_score=true` at 30 seconds.
This covers the C3/C4 scaffold. C1 (WS), C2 empirical cutoff and the C5 week-long test remain.

Run one safe cycle with

```powershell
python -m phase2.quoter --condition-id <condition> `
  --yes-token-id <yes> --no-token-id <no> --cycles 1
```

`--cycles 0` runs until SIGINT/SIGTERM and remains paper-only.

`phase2/market_ws.py` completes C1 with a public subscription to both asset IDs,
`custom_feature_enabled:true`, a separate text `PING` every 10 seconds,
PONG timeout, reconnect with 1→30s backoff and automatic resubscription, filtering
of unrelated markets/assets and batch snapshots. `tick_size_change` moves paper
state to `KILL_REPRICE` and `market_resolved` to `KILL_RESOLVED`. The public stream
cannot see our queue position, so the fill model reports only
`PULL_POSSIBLE_FILL` when a trade or best ask reaches the virtual BUY. This
signals potential stress. Only the authenticated User channel (D6) will
confirm actual fills.

Read-only smoke test on the selected market ran 12 seconds with 64 events, 2 PONGs,
0 reconnects, 0 possible fills and final state `HOLD`. Run with

```powershell
python -m phase2.market_ws --condition-id <condition> `
  --yes-token-id <yes> --no-token-id <no> --seconds 30
```

`phase2/user_ws.py` provides the read-only D6 foundation for the authenticated User channel.
It subscribes by `condition_id` with L2 credentials, receives `order` and `trade` events,
tracks local order state and updates inventory only on terminal
`CONFIRMED`. Repeated `CONFIRMED` is idempotent. `FAILED` leaves inventory unchanged.
An unattributed maker fill stops processing. A partial fill immediately signals
withdrawal of the remaining order. Risk limits cap absolute position at 20 shares
and net cost at $20. Three same-direction fills in 10 minutes trigger a kill and a
15-minute cooldown. After a kill, subsequent normal events cannot restore
`HOLD`.

The client sends a text `PING` every 10 seconds, monitors PONG, reconnects
with 1→30 second backoff and resubscribes. Logs redact the API key, secret and
passphrase. A read-only auth smoke test from Finland ran 12 seconds with 2 PONGs,
0 reconnects, 0 fills and final `HOLD`. No orders were created or funds touched.

```powershell
python -m phase2.user_ws --condition-id <condition> --seconds 30
```

`phase2/reconcile.py` adds a fail-closed REST check at startup and after every
reconnect. While WS is subscribed and buffering incoming events, it reads all pages
of `GET /data/orders` and `GET /data/trades` by condition ID and current
Deposit Wallet positions via Data API `GET /positions`. Positions become the authoritative
inventory baseline. Mark confirmed trade IDs as processed to prevent later WS
duplicates from inflating inventory. Any resting order, pending trade, out-of-scope
response, conflicting duplicate ID or malformed response stops the process.
This is deliberately stricter than future normal operation because ownership
of an unknown resting order cannot be assumed.

Live read-only reconciliation smoke test from Finland returned `0 orders / 0 trades / 0 positions`,
then 2 User WS PONGs, 0 reconnects and final `HOLD`. No POST/DELETE requests.

D6 still requires a durable registry and a coordinated cancel → settlement →
stable snapshots sequence before automatic resumption. Until the full cycle
is ready, kill on any ambiguous reconnect.

### Durable state checkpoint (2026-07-16)

`phase2/store.py` implements separate Phase 2 SQL storage via SQLAlchemy Core.
Free bot SQLite and tables remain unchanged. Production uses PostgreSQL via Psycopg
3. Tables include `phase2_orders`, `phase2_trades`, `phase2_fills`, `phase2_positions`,
`phase2_reconciliation_runs`, `phase2_checkpoints` and schema version. Store money,
prices and sizes as `NUMERIC(38,18)` without floating point. Credentials are excluded.
The owner-only signer remains in a protected external environment. Multi-user B1/B2
encryption falls outside this iteration's authorization.

User WS first restores known order IDs, applied trade IDs, positions and
active fill-streak cooldown from the database. Write each `order`/`trade` in one
transaction. A write failure triggers `KILL_PERSISTENCE_FAILED`. Reconciliation
also replaces positions and writes a checkpoint transactionally. `safe_resume=true`
requires two consecutive identical safety-critical snapshots. The fingerprint
includes order size/status, trade lifecycle and inventory and excludes market value/PnL.
A change in the second snapshot resets stability and produces
`KILL_RECONCILIATION_UNSTABLE`.

The CLI now requires `PHASE2_DATABASE_URL`. Production expects a URL such as
`postgresql+psycopg://...`. A local read-only durability test on isolated SQLite
produced two identical clean snapshots, `stable_count=2`, `safe_resume=true`, then User
WS `HOLD` with no trading requests. This completes the B3/D6 durability foundation.
B3 Postgres service/deployment and D7 automatic cancel/settlement/resume remain.
The SQL schema also passed a test on temporary PostgreSQL 16 on the droplet. Seven
tables, first checkpoint `safe_resume=false` and second identical checkpoint `true`.
The container ran without a published port. We removed it and its temporary Docker
network after testing. The production Free bot never connected to this database.

### Controlled recovery checkpoint (2026-07-16)

`phase2/recovery.py` implements pause → classify → cancel → settlement → stable resume.
Only order IDs recorded in the durable registry qualify for automatic cancellation.
Unknown resting orders trigger `KILL_RECOVERY_UNKNOWN_ORDERS` and remain untouched.
Cancel known IDs via `DELETE /orders` in batches of ≤1000. Verify `canceled` responses
by polling REST until the orders disappear. A pending trade keeps the controller in
`RECOVERY_WAIT_SETTLEMENT`. Retry partial or failed cancellations from the next
snapshot. The overall timeout triggers `KILL_RECOVERY_TIMEOUT`.

Even persisted `safe_resume=true` requires two identical clean snapshots
in the current run. Any existing position currently triggers
`PULL_RECONCILED_POSITION` and blocks automatic resumption until Stage E
inventory rebalancing is implemented. Real cancellation requires the exact setting
`PHASE2_RECOVERY_CANCEL_CONFIRMATION=I_ACCEPT_ORDER_CANCELLATION`. Without it,
a known order triggers `KILL_RECOVERY_CANCEL_REQUIRED`.

The live clean-account test from Finland produced 2 snapshots, `safe_resume=true`, User WS
`HOLD` and `cancel_attempts=0`. Next came an owner-only live batch cancellation test on
an active NVIDIA negRisk reward market (`min_size=20`, competition=0). One post-only
BUY YES `20 @ 0.02` (maximum notional $0.40) was first recorded in the durable registry.
The controller then issued one batch `DELETE /orders`. The result was 3 snapshots
(open → clean → clean), `safe_resume=true`, no emergency fallback,
`0 open orders / 0 trades / 0 positions`, collateral `26.000000 → 26.000000`.
A repeat check 10 seconds later showed the same zeros and balance. No fills.

Before live testing we closed another settlement gap. A new `CONFIRMED` trade
absent from the durable ledger loaded at recovery startup now triggers
`PULL_RECOVERY_NEW_CONFIRMED_TRADE` even when Data API positions still show zero.
This prevents premature resumption during position indexing lag. Controlled recovery
passed mechanical tests. Until the inventory manager and shared quoter loop are ready,
it remains a pre-live check and does not authorize continuous farming.

## Phase definition of done

Phase 2 qualifies as stable for billing and Phase 3 after ≥2 weeks of live farming
on 1–3 markets without manual intervention, measured net results (rewards − fills − fees)
that are positive or explicitly accepted, a kill switch and engine restarts tested
in live operation, and dashboard figures matching polymarket.com.
