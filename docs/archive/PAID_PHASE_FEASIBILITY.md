# PAID_PHASE_FEASIBILITY.md

> **Historical planning document.** Owner-only LP auto-farming is implemented. See the [current status](../../README.md#status) and [owner pilot record](../phase2-owner-pilot-2026-07-18.md) for the running design. Earlier checklists and Option B assumptions predate the current signer.

> **SECURITY CORRECTION 2026-07-16** — reviewing the official SDK disproved
> the “Key model and onboarding — DECIDED” section below. L2 credentials
> provide HMAC authentication but cannot create EIP-712/POLY_1271 signatures for new orders.
> Multi-user Phase 2 remains blocked pending verification of a scoped session
> signer. Only an owner test with a separate low-balance wallet is authorized.

A candid assessment of Phase 2 (auto-quoter) feasibility based on the information
available in `PAID_PHASE.md` and `PLAN.md` on 2026-06-20.

In brief for the owner, **the project is technically feasible. The blockers
are economic risk (adverse selection) and three decisions from you.**

---

## Verdict

`PAID_PHASE.md` covers the technical unknowns that typically stall exchange
integrations. Authentication, wallet type, SDK, gasless relayer, heartbeat,
tick_size_change, cancellations, CTF split/merge/redeem, resolution and contract
addresses are documented in advance with working snippets.
Quoter development can therefore start immediately without a research phase.

Feasibility does not imply profitability. The reward pool is the prize before
costs. The assessment below groups risks by severity.

---

## Low risk (ready to implement)

| Component | Status | Source |
|---|---|---|
| L1/L2 auth, API key derivation | documented, idempotent | PAID_PHASE §Auth |
| Deposit wallet POLY_1271 (signatureType=3) | deterministic address, relayer | PAID_PHASE §Wallet |
| Gasless relayer (deployment, approvals, CTF) | URL, workflow and transaction states | PAID_PHASE §Relayer |
| GTC order placement and cancellation | `create_and_post_order` / `cancel*` snippets | PAID_PHASE §Placing/Cancel |
| Builder code attribution | native bytes32 field in V2 | PAID_PHASE §Placing |
| Scoring check (`is_order_scoring`) | REST + SDK | PAID_PHASE §Scoring |
| 24/7 infrastructure (Docker, VPS, health check) | **proven in Phase 1** | DEPLOY.md |

The design is already modular. `Scanner` + `Notifier` (Phase 1) remain read-only.
`Quoter` + `Risk Manager` run separately and leave read-only paths intact.

---

## 2026-06-20 update — documentation gaps closed

We retrieved a full snapshot of docs.polymarket.com and organized the details in
`PAID_PHASE_API_DETAILS.md`. It now covers the previously uncertain areas,
including exact WebSocket URLs and event schemas, dual heartbeat (WS PING 10s + REST
`/heartbeats`), rate limits (ample headroom), tick grid, complete scoring math,
error taxonomy (transient vs terminal) and matching engine restart handling
(425 + two minutes post-only). **No new blockers emerged.** The file clarifies
several quoter requirements, including two separate heartbeats,
`postOnly:true` to ensure maker status, scoring from a size-cutoff-adjusted midpoint
and `custom_feature_enabled:true` to receive `market_resolved`.

## Medium risk (challenging but manageable)

- **Real-time heartbeat loop.** Send `POST /heartbeat` every 5s or ALL orders
  are canceled after 10s+5s. Never block the event loop. Apply the Phase 1
  lessons from `concurrent_updates(True)` and moving expensive per-user ratings
  into one pass per tick. Keep heavy work off the heartbeat loop and run
  the heartbeat as a separate high-priority task.
- **Two WebSocket channels.** Market (tick_size_change ⚠️, market_resolved) + User
  (fills/cancels). Require reliable reconnection and idempotent event processing.
- **tick_size_change.** When price crosses 0.04/0.96 the exchange rejects old
  orders. Cancel all orders for the market and repost on the new grid.
- **Midpoint repricing and inventory rebalancing.** This requires full market-making
  logic. Aggressive replacement resets `oas` and can prevent scoring entirely.
  Reprice only when the spread exceeds `max_spread`.

---

## High risk (fundamental limits of software)

- **Adverse selection.** Informed flow takes your quotes just before a price
  move. You might earn $5/day in rewards and lose $50 on inventory.
  `Pull-on-signal` (withdrawing preemptively on volume spikes) reduces this
  risk without eliminating it. Atomic matching requires withdrawal before a
  specific taker order arrives. This is why tests use tiny amounts.
- **Reward pool ≠ profit.** The headline pool can mislead. Actual return
  equals rewards − inventory losses − fees. The Phase 1 detector already
  accounts for this (payout gate, effective_competition), but live trading
  requires verification with real money.

---

## Key model and onboarding — DECIDED and VERIFIED in the live UI (historical, superseded)

We chose **Option B — CLOB API keys** (PLAN §9). The user's private key
**never reaches our server**. Our original review of private key requirements
concluded that the full 24/7 quoter trading cycle (placing, canceling and
replacing orders) ran on L2 API keys alone, with the private key needed
only for one-time setup performed by users on the website.

**2026-07-08 — considered confirmed at the time.** We documented live onboarding
on a fresh Polymarket test account screenshot by screenshot (full description in
`PAID_PHASE.md` §“Onboarding — confirmed live”, originally marked resolved in
`PHASE2_BUILD_PLAN.md` Stage A / S1). The UI explicitly divides onboarding
into three one-time wallet signatures (Deploy Wallet → “Sign a message to
**generate your API keys**” → Approve Tokens). Users perform these in their browser
before receiving key/secret/passphrase. We inferred from the docs and the UI
wording that all subsequent trading relied on these keys. A single approval
covers all markets through the shared CTF contract.

**One-time steps on the Polymarket website**
1. Fund the deposit wallet with pUSD.
2. Settings → Builders → Create Builder Profile (any name, instant, no
   approval) → API keys → Create New → complete “Enable Trading” (the three
   signatures above). Obtain key/secret/passphrase.

**Steps in the bot**
1. `/wallet` → paste key/secret/passphrase (encrypted with Fernet/KMS,
   never logged).
2. The bot would then trade using those keys.

**Merge/redeem** (cashing out winning tokens after resolution) falls outside
reward farming and the quoter loop. Users can handle this themselves or
enable Polymarket's **Settings → Trading → “Auto-redeem wins”** toggle
(verified on the same test account). Once enabled, redemption happens
automatically without the bot. We therefore needed no private key for
auto-redemption and considered the design consistent with Option B.

## Blockers before development — owner decisions

Two financial decisions remain for the owner.

1. **Starting capital.** How much pUSD to allocate to initial tests. The
   recommendation below is to start with an amount you can afford to lose entirely.
2. **Risk limits.** Maximum capital per market, maximum aggregate exposure,
   stop-loss and kill switch.

---

## Recommended path to minimize capital risk

1. **Paper trading first.** Run the full quoter logic (repricing, scoring,
   inventory) against the live order book without placing real orders. Log
   what the bot *would place* and compare with `is_order_scoring` logic. Zero capital.
2. **One market, minimum size.** Start live testing on a single
   low-competition market (daily “Up/Down”, Reward=1) at `min_size` with
   a hard kill switch. Use real funds to verify heartbeats, reconnection
   and resolution. Earning a profit is outside the test scope.
3. **Risk Manager before scaling.** Set exposure limits and stops before
   adding markets. Otherwise adverse selection can quietly drain capital.
4. **Only then add multiple markets and AI Advisor (Phase 3).**

---

## Summary

- Technically feasible with complete documentation and no separate research phase required.
- Complexity is moderate for real-time infrastructure and high for risk logic.
- The main risk is economic (adverse selection).
- Original key model (Option B, since disproved) assumed private keys stayed off our
  server, users performed one-time setup online and the bot ran on API keys.
- Two owner decisions are needed before launch (capital and risk limits).
- Sequence — paper trading → one market with tiny amounts → risk manager → scaling.
