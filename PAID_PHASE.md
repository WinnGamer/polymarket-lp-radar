# PAID_PHASE.md

> **SECURITY CORRECTION 2026-07-16:** L2 CLOB/Builder credentials НЕ заменяют
> order signer. Утверждения ниже в разделе «Key model — DECIDED» и walkthrough,
> что весь quoter работает только на `key/secret/passphrase`, устарели и не
> должны использоваться для реализации. Новый ордер требует owner/private-key
> signer либо поддерживаемый session signer. Текущий разрешённый этап — только
> owner-only spike на отдельном малом кошельке; пользовательская модель ключей
> снова открыта.

Reference for any AI agent implementing Phase 2 (auto-quoter) and Phase 3 (AI advisor).

> **CURRENT STATUS 2026-07-27:** the file-backed local owner-only Safe pilot is
> live on Helsinki. It can run one explicitly confirmed LP farm with bounded
> V2 limit orders, live WebSocket monitoring, ID-scoped cancellation,
> reconciliation, and reward telemetry. It is not general-user auto-farming:
> the customer signer/onboarding, dedicated account isolation, revocation, and
> recovery paths must be completed and tested before that is enabled. This
> status note overrides older historical text that describes the isolated
> 26-pUSD Deposit-Wallet spike as the only live signing path.
Phase 1 (Free MVP detector) is already live — don't touch its read-only paths.

> **See also `PAID_PHASE_API_DETAILS.md`** — pulled verbatim from
> docs.polymarket.com (2026-06-20): exact WebSocket URLs + event schemas, the
> dual heartbeat (WS `PING` 10s **and** REST `/heartbeats`), rate limits, tick
> grid, full reward-scoring math, the complete error-code taxonomy
> (transient vs terminal), and matching-engine restart / post-only handling.
> That file is the authoritative real-time-loop reference; this file is the
> SDK/wallet/relayer/CTF setup.

---

## Wallet types for winngamer

**Active owner-only path (2026-07-27):** main Polymarket Safe,
`signatureType=2`, with the Safe as maker/funder and the local Helsinki EOA as
signer. The historical 26 pUSD test path used a Deposit Wallet
(`POLY_1271`, `signatureType=3`) and is not the active production wallet.

**Historical Builder account note:** winngamer created CLOB API keys via the
**Builders tab** for a **Deposit Wallet (POLY_1271, signatureType=3)**. This is
the new-API-user path; existing Proxy/Safe wallets use types 0–2.

Key facts about deposit wallets:
- Per-user ERC-1967 proxy deployed by factory
- Address is **deterministic** — derive with `get_expected_deposit_wallet()` (Python) or `deriveDepositWalletAddress()` (TS)
- **pUSD must be held in the deposit wallet** (not in the EOA) — EOA pUSD doesn't count as CLOB buying power
- **Token approvals must be made FROM the deposit wallet** (via a relayer WALLET batch), not from the EOA
- CLOB orders: `signatureType=3`, `maker=deposit_wallet`, `signer=deposit_wallet`
- Two signature types exist and are NOT interchangeable:
  - **WALLET batch** (for on-chain ops: approvals, splits, merges): normal 65-byte EIP-712 signed over `DepositWallet` domain
  - **CLOB order (POLY_1271)**: ERC-7739-wrapped, longer than standard ECDSA

Contract addresses:
```
Deposit Wallet Factory (Polygon mainnet): 0x00000000000Fb5C9ADea0298D729A0CB3823Cc07
Deposit Wallet Beacon (new wallets):      0x7A18EDfe055488A3128f01F563e5B479D92ffc3a
```

---

## Python SDKs for Phase 2

| Package | Install | Use for |
|---------|---------|---------|
| `py-clob-client-v2` | `pip install py-clob-client-v2` | CLOB trading: post/cancel orders, open orders, trades, balance allowance, order scoring |
| `py-builder-relayer-client` | `pip install py-builder-relayer-client` | Gasless relayer: deploy deposit wallet, execute WALLET batches (approvals, CTF ops) |
| `py-builder-signing-sdk` | `pip install py-builder-signing-sdk` | Builder credentials (used internally by relayer client) |
| `polymarket-client` | `pip install polymarket-client` | New unified SDK (beta): discovery, streams, trading — future preferred path |

The existing `app/` uses direct HTTP calls (no SDK) — that's fine for Phase 1. Phase 2 should use `py-clob-client-v2` + `py-builder-relayer-client`.

### Minimal Phase 2 client setup

```python
import os
from py_builder_relayer_client.client import RelayClient
from py_builder_signing_sdk.config import BuilderApiKeyCreds, BuilderConfig
from py_clob_client_v2 import ClobClient, ApiCreds, SignatureTypeV2

# Relayer (gasless wallet ops + approvals)
builder_config = BuilderConfig(
    local_builder_creds=BuilderApiKeyCreds(
        key=os.environ["BUILDER_API_KEY"],       # same as CLOB_API_KEY
        secret=os.environ["BUILDER_SECRET"],
        passphrase=os.environ["BUILDER_PASS_PHRASE"],
    )
)
relayer = RelayClient(
    os.environ["RELAYER_URL"],  # https://relayer-v2.polymarket.com
    137,
    os.environ["PRIVATE_KEY"],
    builder_config,
)
deposit_wallet = relayer.get_expected_deposit_wallet()

# CLOB client (order placement/cancellation)
clob = ClobClient(
    host="https://clob.polymarket.com",
    chain_id=137,
    key=os.environ["PRIVATE_KEY"],
    creds=ApiCreds(
        api_key=os.environ["CLOB_API_KEY"],
        api_secret=os.environ["CLOB_SECRET"],
        api_passphrase=os.environ["CLOB_PASS_PHRASE"],
    ),
    signature_type=SignatureTypeV2.POLY_1271,
    funder=deposit_wallet,
)
```

---

## Gasless relayer

Polymarket pays all gas — **no POL needed in the wallet**.

- **URL**: `https://relayer-v2.polymarket.com`
- **Auth**: Builder API key/secret/passphrase (winngamer already has these) OR separate Relayer API Key from Settings > API Keys
- **Covers**: wallet deployment, token approvals, CTF split/merge/redeem, transfers

Transaction states: `STATE_NEW → STATE_EXECUTED → STATE_MINED → STATE_CONFIRMED` (✓) | `STATE_FAILED`, `STATE_INVALID` (✗)

First-time wallet setup flow:
```python
deposit_wallet = relayer.get_expected_deposit_wallet()
relayer.deploy_deposit_wallet().wait()      # deploy if not yet deployed
# Then submit WALLET batch to approve CTF_EXCHANGE to spend pUSD and conditional tokens
# Then sync CLOB: clob.update_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))
```

---

## LP reward farming order strategy

**Order type**: GTC (Good Till Cancelled) limit orders ONLY. FOK/FAK don't rest on the book and never score.

**Two-sided quoting near midpoint**:
```
S(v, s) = ((v - s) / v)^2 * b

v = market max_spread in cents
s = your order's spread from midpoint in cents (must be ≤ v)
b = in-game multiplier (increases as order ages)
```

- `c = 3.0`: two-sided scores up to 3× single-sided
- **Normal prices (midpoint 0.10–0.90)**: place both bid and ask; min(bid_score, ask_score) is used, but you still get credit for the better side if one is weak
- **Extreme prices (midpoint <0.10 or >0.90)**: BOTH sides MANDATORY — only min(bid, ask) scores; one side alone = zero score
- Tighter spread → quadratically higher score
- Capital locked: ≈`min_size` dollars (bid) + ≈`min_size × (1 - price)` dollars (ask) per market

**`oas` (min order age, seconds)**:
- Available from `GET https://clob.polymarket.com/clob-markets/{condition_id}` (field `oas`)
- Order must be live `oas` seconds before any given sample counts it
- **Don't cancel-and-replace aggressively** — restarting the clock can mean never scoring
- Strategy: only reposition if your spread drifted outside `max_spread`; tolerate small midpoint moves

---

## CRITICAL: Heartbeat (there are TWO — don't conflate them)

1. **REST order heartbeat** — keeps your *orders* alive:
   ```
   POST https://clob.polymarket.com/heartbeats    (L2 auth required)
   ```
   The current V2 API returns `{"heartbeat_id":"..."}`. Preserve that ID and
   pass it as `heartbeat_id` on the next call; an empty/malformed response is a
   fail-closed signal. This was verified against the live API from Finland on
   2026-07-16 with zero open orders.
   **If not sent regularly, ALL open orders are auto-cancelled** (dead-man's
   switch for an unresponsive bot). The quoter's main loop MUST maintain this.
   (Our existing note used ~5s cadence; treat that as the safe upper bound until
   re-confirmed — send well inside any window. Path is `/heartbeats`, plural.)
   This scope is account-wide, not limited to orders created by the current bot
   process. Manual resting orders therefore cannot safely coexist with an active
   auto-farm session: stopping its heartbeat can cancel them too. Live auto-farm
   fails closed unless the authenticated account has zero pre-existing orders.
2. **WebSocket ping** — keeps your *socket* alive: send `PING` every 10s on the
   market/user channels or the connection drops (see `PAID_PHASE_API_DETAILS.md` §1).

If the event loop freezes, BOTH lapse and orders vanish — so the heartbeat tasks
must be high-priority and never blocked by heavy work (same lesson as the Phase 1
`concurrent_updates` fix).

---

## CRITICAL: tick_size_change

Watch the **WebSocket Market channel** for `tick_size_change` events.

Triggered when Yes price crosses **0.04** or **0.96** (tick size changes grid).
Old orders at prices not on the new grid are **rejected by the exchange**.
Response: cancel all orders for that market, re-fetch tick size, re-post at valid prices.

---

## Cancel endpoints (all require L2 auth)

```python
from py_clob_client_v2.clob_types import OrderMarketCancelParams, OrderPayload

clob.cancel_order(OrderPayload(orderID="0x..."))                   # single (V2 typed)
clob.cancel_orders(["0x...", "0x..."])                             # multiple
clob.cancel_all()                                                  # all markets
clob.cancel_market_orders(OrderMarketCancelParams(                 # by market/token
    market="0xcondition...", asset_id="..."))
```

REST:
```
DELETE /order          body: {"orderID": "0x..."}
DELETE /orders         body: ["0x...", ...]
DELETE /cancel-all
DELETE /cancel-market-orders   body: {"market": "0x...", "asset_id": "..."}
```

Response always: `{"canceled": [...], "not_canceled": {id: reason}}`

### Controlled recovery after start/reconnect

`phase2/recovery.py` is the only automatic recovery path:

1. Pause quoting and fetch authenticated open orders/trades.
2. Compare every resting order ID with the durable Phase 2 registry.
3. Unknown order → fail closed; never auto-cancel a possible manual order.
4. Known order → batch `DELETE /orders` (≤1000 IDs), then trust only the next REST
   snapshot, not the cancellation response alone.
5. Wait until no resting orders and every recent trade is terminal
   (`CONFIRMED`/`FAILED`).
6. Require two identical safety-critical snapshots in the current process run before
   `safe_resume=true`; timeout remains stopped.

Automatic cancellation is disabled unless
`PHASE2_RECOVERY_CANCEL_CONFIRMATION=I_ACCEPT_ORDER_CANCELLATION` exactly. Cancellation
is risk-reduction and remains available independently of quote placement; this flag
must never enable posting orders.

Owner-only live evidence (2026-07-16): a registered post-only order for 20 shares was
removed by one V2 batch cancel; two subsequent clean snapshots enabled resume. No
fill occurred, no position appeared, and collateral was unchanged. A newly observed
`CONFIRMED` trade still blocks resume even before Data API position indexing catches
up (`PULL_RECOVERY_NEW_CONFIRMED_TRADE`). That snapshot is persisted before stop.
On restart the trade is hydrated as applied, its position is restored, and two
identical current snapshots converge to `PULL_RECONCILED_POSITION`; the quoter does
not loop forever on the same missed WebSocket fill and cannot post a new quote.

### Unified owner-only quote cycle

`phase2/owner_quoter.py` is the finite integration gate before any continuous loop.
Its default `paper` mode uses only public market data and never loads a signer. Armed
mode additionally requires both exact phrases:

```
PHASE2_LIVE_CONFIRMATION=I_ACCEPT_REAL_MONEY_RISK
PHASE2_AUTOMATION_CONFIRMATION=I_ACCEPT_AUTOMATED_QUOTING
```

Armed lifecycle: geoblock check → controlled recovery → Market/User WebSocket ready
→ successful REST heartbeat → locally sign both V2 GTC legs → compute and persist
both deterministic order hashes **before** `POST /orders` → batch post-only → hold
for a finite interval → cancel every accepted known ID → controlled recovery.

Batch posting is not treated as atomic. If only one leg is accepted, or an
acknowledged `orderID` differs from the locally signed hash, every accepted ID is
first added to the durable known-order registry and then canceled. A heartbeat
failure, either WebSocket reconnect, `tick_size_change`, resolution, possible market
fill, partial order fill, or authenticated trade event pulls the quote. Posting is
never enabled by the cancellation confirmation alone.

The live process must run from an allowed jurisdiction. Production was migrated
to the dedicated Helsinki server; the old DigitalOcean Frankfurt container is
disabled (`restart=no`, exited) and kept only as rollback. Both Helsinki IPv4 and IPv6
routes must independently return `blocked=false` and country `FI` immediately before
an armed cycle.

Owner-only unified live evidence (2026-07-16, Finland): on the then-highest-rated
reward market with `min_size=20`, the cycle posted two neg-risk BUY legs (20 shares
each, total maximum notional below $20), maintained the rotating REST heartbeat,
held beyond `oas=30`, and received `true` for both IDs from batch
`/orders-scoring`. It then canceled both IDs and reached `safe_cleanup=true` after
two clean REST snapshots. A delayed check showed 0 open orders, 0 trades,
0 positions, and the same 26 pUSD collateral balance. Durable order rows are marked
`CANCEL_REQUESTED` after the cancel response and only `CLOSED_RECONCILED` after the
clean recovery gate, so missing/delayed User WebSocket cancellation events cannot
leave a stale `LIVE` ledger status.

### Finite continuous owner session

`--mode session` keeps one validated two-sided quote resting for a bounded session
instead of canceling/reposting on a fixed cadence. A public snapshot guard runs at
`--reprice-interval`: the existing quote is retained while it remains tick-aligned,
post-only, and inside the current reward zone. Only `PULL_REPRICE` may start another
cycle, and only after both IDs are canceled plus clean recovery. The session is
bounded by `--hold-seconds` (total wall time) and `--max-cycles` (1..10); exhausting
the reprice limit kills the session. Scoring is checked once shortly after `oas`
while the orders remain live.

No automatic re-quote follows a possible/confirmed fill, partial fill, position,
non-scoring result, exchange-side order cancellation, failed trade, resolution,
WebSocket reconnect, heartbeat failure, malformed API response, or failed cleanup.
Those signals end the whole session fail-closed.

Owner-only session evidence (2026-07-16, Finland): a 75-second session kept one
20+20-share neg-risk pair live without churn, passed the post-`oas` scoring check,
ran the public reward-zone guard every 10 seconds, then canceled both orders and
finished `safe_cleanup=true`. The delayed snapshot again showed 26 pUSD, 0 open
orders, 0 trades, and 0 positions; every durable test-order row was
`CLOSED_RECONCILED`.

A later identity revalidation caught stale test IDs before signing: the previously
recorded condition belonged to an unrelated song market, not the supplied
`2nd Largest Company end of August?` event. Live tests therefore resolved the event
again and used its Apple outcome (`min_size=20`, `max_spread=4.5`, then-current
reward 181 pUSD/day) instead of trusting copied IDs. Two bounded sessions (180 and
300 seconds) each posted 20 YES + 20 NO shares for at most 19.80 pUSD, passed the
two-order scoring check, canceled both orders, and reconciled flat. No external fill
arrived; none was manufactured through self-trading. Final state remained exactly
26 pUSD and zero orders, trades, positions, YES, or NO tokens.

Helsinki revalidation (2026-07-18): the signer, POLY_1271 Deposit Wallet, CLOB L2
credentials, and Builder/Relayer credentials were moved to the dedicated server and
passed read-only identity/auth checks. A mechanical post-only 20-share order was
accepted and immediately canceled with no fill. During candidate selection,
`/sampling-markets` still showed one fast earnings market near 0.595 while its live
book had already moved to 0.92/0.99. The detector now replaces the sampling snapshot
price with `(best_bid + best_ask) / 2` whenever the same competition pass has a
two-sided live book; one-sided books retain the snapshot fallback. The exact monetary
cap comparison also uses decimal arithmetic, so the `0.68 * 20` boundary at 13.60
no longer fails because of binary-float noise.

After those guards passed 388 Linux tests, a finite armed cycle on the then-current
Claude Opus reward market posted 20 YES at 0.69 and 20 NO at 0.30 (19.80 pUSD total,
`min_size=20`, `max_spread=4.5`, `moas=30`, neg-risk), maintained heartbeat, and
returned `scoring=2`. It canceled both orders and returned `safe_cleanup=true` with
inventory `FLAT`. Independent REST and durable-store audits showed 0 open orders,
0 trades, 0 fills, 0 positions, 26 pUSD collateral, every test order
`CLOSED_RECONCILED`, and a stable safe-resume checkpoint.

### Owner-armed one-sided unwind

`phase2/unwind.py` is a separate SELL-only recovery surface. It is not part of the
normal two-sided quoter and cannot buy the missing outcome. `--mode unwind` requires
all normal live/automation confirmations plus the exact additional phrase:

```
PHASE2_UNWIND_CONFIRMATION=I_ACCEPT_MAKER_ONLY_INVENTORY_UNWIND
```

Before signing one order it requires two identical REST position snapshots, an
exact `ONE_SIDED_YES` or `ONE_SIDED_NO` decision, matching live condition/token and
neg-risk metadata, a size at least equal to the market minimum and no larger than
the owner cap, a post-only/tick-aligned best-ask SELL price, and a worst-case
realized loss no larger than `--max-unwind-loss`. Polygon must independently show
the exact same one-sided token balance and zero opposite tokens.

The signed order hash is persisted before POST. The finite cycle maintains the
five-second REST heartbeat and polls authoritative orders/trades. A partial fill,
missing order, pending trade, unknown order, heartbeat failure, or ambiguous POST
immediately enters deterministic cancellation plus recovery. Remaining inventory
stays owner-review-only; inventory below the market minimum is never enlarged just
to make it tradable. A live public-book dry run against the validated Apple market
produced a non-signing plan to SELL 20 YES at 0.51 with a 0.50 average cost and
zero modeled realized loss. The fully wired live CLI was also run while the wallet
was flat; it returned `HOLD`, posted/canceled zero orders, and reported
`safe_cleanup=true`.

---

## Placing orders

```python
from py_clob_client_v2 import OrderArgs, OrderType, PartialCreateOrderOptions
from py_clob_client_v2.order_builder.constants import BUY, SELL

response = clob.create_and_post_order(
    OrderArgs(
        token_id="YES_TOKEN_ID",
        price=0.49,
        size=100,           # shares (must be ≥ rewards.min_size)
        side=BUY,
        builder_code=os.environ["POLY_BUILDER_CODE"],  # ALWAYS include for attribution
    ),
    options=PartialCreateOrderOptions(
        tick_size="0.01",   # from market object or getTickSize()
        neg_risk=False,     # True for neg_risk markets
    ),
    order_type=OrderType.GTC,
)
# response["orderID"], response["status"], response["success"]
```

**Builder code in CLOB V2**: native `builder_code` (bytes32) field in the order struct — NOT via headers as in V1. Always include winngamer's builder code.

---

## Order scoring check

```python
from py_clob_client_v2 import OrderScoringParams
scoring = clob.is_order_scoring(OrderScoringParams(orderId="0x..."))
```

REST: `GET /order-scoring?orderId=0x...`
Criteria: live market + size ≥ min_size + spread within max_spread + lived `oas` seconds.

---

## WebSocket channels (for Phase 2 real-time loop)

| Channel | Auth | Key events |
|---------|------|-----------|
| Market (public) | None | `book`, `price_change`, `last_trade_price`, `tick_size_change` ⚠️, `market_resolved` |
| User (L2) | L2 | `order` (fill/cancel/status), `trade` (your fills) |

Subscribe to **Market channel** for all markets being quoted → detect `tick_size_change` and `market_resolved`.
Subscribe to **User channel** → detect fills, cancels, partial fills.

---

## Neg-risk markets

- `neg_risk=True` in `PartialCreateOrderOptions`
- Routes to `NEG_RISK_EXCHANGE` contract instead of `CTF_EXCHANGE`
- Multi-outcome structure: No token in one market can convert to Yes in all other linked outcomes
- Detect via `neg_risk` field on market object from `/sampling-markets`

---

## Contract addresses (Polygon mainnet, chain_id=137)

```
pUSD:                  0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB  (ERC-20, 6 decimals)
USDC.e (underlying):   0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174
CTF:                   0x4D97DCd97eC945f40cF65F87097ACe5EA0476045  (ERC-1155 outcome tokens)
CTF_EXCHANGE:          0xE111180000d2663C0091e4f400237545B87B996B  (standard markets)
NEG_RISK_EXCHANGE:     0xe2222d279d744050d28e00520010520000310F59  (neg-risk markets)
CTF_COLLATERAL_ADAPTER:          0xAdA100Db00Ca00073811820692005400218FcE1f
NEG_RISK_CTF_COLLATERAL_ADAPTER: 0xadA2005600Dec949baf300f4C6120000bDB6eAab
LEGACY_NEG_RISK_ADAPTER:         0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296  (deprecated CLOB v1)
CollateralOnramp:      0x93070a847efEf7F70739046A929D47a521F5B8ee  (USDC.e → pUSD)
UMA Adapter:           0x6A9D222616C90FcA5754cd1333cFD9b7fb6a4F74  (oracle for resolution)
```

---

## CTF token operations (inventory management)

### Inventory state machine

`phase2/inventory.py` classifies reconciled YES/NO balances before quoting:

| State | Meaning | Current action |
|---|---|---|
| `FLAT` | no outcome tokens | `RESUME_ALLOWED` |
| `ONE_SIDED_YES/NO` | directional inventory | owner review; never market-hedge automatically |
| `PAIRED` | equal YES+NO | durable `PROPOSE_MERGE` |
| `SKEWED_YES/NO` | mergeable pair plus directional excess | propose partial merge + owner review |
| `OVER_LIMIT` | shares or cost exceed owner hard limit | owner intervention |
| `RESOLVED_WAIT` | resolution seen, redemption not authoritative yet | wait |
| `REDEEM_READY` | Data API reports the resolved position redeemable | durable `PROPOSE_REDEEM` |

Only `FLAT` may resume quoting. Every decision is stored in
`phase2_inventory_decisions` (schema v5), including balances, paired/excess shares,
cost, reason, and `auto_execute=false`. The v1-to-v2 migration is additive. Unknown
tokens, negative/malformed values, or decision-persistence failure stop fail-closed.
The live owner database was migrated and a real REST reconciliation returned
`FLAT` with 0 orders, 0 trades, and 0 positions on 2026-07-16. The same additive
migration was smoke-tested against an ephemeral PostgreSQL 16 instance. Schema v5
has 11 tables, including `phase2_inventory_decisions`, `phase2_ctf_proposals`,
`phase2_relayer_payloads`, and `phase2_relayer_submissions`.

All outcome tokens are ERC-1155. Every Yes+No pair is backed by exactly $1 pUSD.
All ops are gasless via the relayer.

The direct CTF calls documented before July 2026 are no longer valid for pUSD.
All split/merge/redeem calldata keeps the CTF-compatible ABI but must target the
current thin collateral adapter: `CTF_COLLATERAL_ADAPTER` for standard markets or
`NEG_RISK_CTF_COLLATERAL_ADAPTER` for neg-risk markets. The old
`0xd91E...` CLOB v1 adapter is deprecated and must never be selected for CLOB v2.
Routing requires an explicit boolean; there is no default.

**Split** ($100 pUSD → 100 Yes + 100 No):
```python
# Build splitPosition(pUSD, 0x0, conditionId, [1,2], amount)
# Target CtfCollateralAdapter or NegRiskCtfCollateralAdapter, never CTF directly.
```

**Merge** (100 Yes + 100 No → $100 pUSD): inverse of split, requires equal amounts of both tokens.

`phase2/ctf.py` builds deterministic Deposit Wallet calldata proposals only:

- split selector `0x72ce4275` and merge selector `0x9e7212ad`, with amounts
  converted to pUSD's 6-decimal raw units;
- redeem selector `0x01b7037c`, both index sets `[1,2]`, no amount (entire balance);
- approval dry-run: ERC-20 `approve` plus ERC-1155 `setApprovalForAll` for the
  two exchanges and two current collateral adapters (8 calls total), or a scoped
  two-call proposal for the adapter selected by live `neg_risk` routing.

Every proposal has `auto_execute=false`, is idempotently stored by SHA-256 digest as
`DRY_RUN`, and the module deliberately exposes no `RelayClient` or submit method.
Only authoritative inventory decisions can create merge/redeem proposals. Live
read-only verification confirmed that the derived Deposit Wallet matches the
configured wallet and that exchange allowances are sufficient. Adapter allowances
are verified directly through Polygon RPC. Automatic inventory operations remain a
later, separately armed gate.

### Offline Deposit Wallet batch signing gate

`phase2/relayer_payload.py` turns a non-executable CTF proposal into the official
Deposit Wallet `Batch` EIP-712 request without submitting it. The signer is the
owner EOA; the EIP-712 domain is `DepositWallet` version `1`, chain ID `137`, with
the Deposit Wallet as `verifyingContract`. Before signing, the caller must obtain
the current relayer nonce through the read-only nonce endpoint and choose a deadline
between 30 and 900 seconds from the local clock. Live submission requires at least
540 seconds remaining and uses the current official SDK default of 600 seconds.
Malformed nonce/deadline values,
an owner mismatch, an executable proposal, or failed local signature recovery stop
fail-closed.

The full signed SDK request exists only in process memory. Public output redacts the
65-byte signature. `phase2_relayer_payloads` stores only the owner/wallet, nonce,
deadline, proposal/calls/signature SHA-256 digests, payload fingerprint, and local
verification result. It never stores the private key, raw signature, calldata
request object, or Builder credentials. The module deliberately has no
`RelayClient`, `/submit`, or execution method.

### Owner-armed relayer submission gate

`phase2/relayer_submit.py` is the only submission boundary. It requires the full
`OWNER_SUBMIT:<fingerprint>` token, re-verifies the exact in-memory SDK request,
owner, Deposit Wallet, current nonce, official factory, calls, signature recovery,
fingerprint, and remaining deadline immediately before POST. It durably inserts a
one-shot `SUBMIT_INTENT` before network I/O. The same fingerprint can never be
submitted twice. Explicit HTTP 400 rejection is recorded as `REJECTED`; an ambiguous
network result is `UNKNOWN` and cannot be retried without reconciliation. Accepted
transactions are stored with public transaction ID/hash and must reach confirmed
state.

The first live owner-only mechanical gate was completed on 2026-07-16 using one
idempotent pUSD `approve(MAX)` call to the already-approved official Neg Risk
Exchange. A 300-second payload was explicitly rejected before transaction creation
as `deadline too soon`; nonce remained `1`. A new 600-second fingerprint was then
confirmed on Polygon in block `90342861`:
`0xd24f2aa74c0f5085b91546ab0a4bc5bd04ed52b3845045b50ccb7c9c59275dff`.
Nonce advanced `1 -> 2`; collateral remained exactly `26 pUSD`, allowance remained
`MAX`, and orders/trades/positions remained `0/0/0`. No funds or outcome tokens were
transferred. This validates the relayer mechanics only; automatic merge/redeem still
require authoritative non-flat inventory and a separate owner arm.

The current pUSD adapter routing was then verified live on 2026-07-16 against the
selected neg-risk market. A scoped two-call approval enabled pUSD allowance and CTF
operator access for `NegRiskCtfCollateralAdapter`:
`0x09dba0464e0b2a4340e792dda42b79074aaa5ce3e94bc711841c6ecf16d54007`.
An owner-armed 1 pUSD round-trip then completed:

- split `26 pUSD -> 25 pUSD + 1 YES + 1 NO`:
  `0x799a015b21e0e920a638f3fb025aa6ce24c237793fa45c68a47d35313b2af339`;
- merge `25 pUSD + 1 YES + 1 NO -> 26 pUSD`:
  `0x70a3a30c05b84cf64483f4d79d2c41a01350b1cdbc2b0b87c38a9c1e2a7d6a86`.

Both reached `STATE_CONFIRMED`; nonce advanced `3 -> 5`. Final on-chain balances
were exactly `26 pUSD`, `0 YES`, and `0 NO`.

### Stable paired-inventory gate (live-verified 2026-07-16)

`phase2/recovery.py` requires two identical authoritative REST snapshots before
inventory may be acted on. `phase2/inventory_relayer.py` then permits automatic
merge only when all of the following are true:

- the reconciled state is an exact `PAIRED` YES+NO position with no excess;
- at least two identical snapshots were observed in the current recovery run;
- Polygon balances exactly match the proposed amount;
- the routed current collateral adapter has sufficient pUSD allowance and CTF
  operator approval;
- there is no unresolved submission journal entry for the same proposal;
- the exact owner confirmation and the configured merge cap are present.

One-sided, skewed, over-limit, stale, ambiguous, or mismatched states fail
closed. They are never automatically hedged or partially merged. The dedicated
`--mode inventory --auto-merge` path has no order-posting gateway, so it can be
used for recovery without risking a new CLOB order while Data API state settles.

The complete path was verified live with a second 1 pUSD round-trip. An
owner-armed split produced `25 pUSD + 1 YES + 1 NO`:
`0x461d43afd5cd601dc39216f4c2e0962b97f23228b6fa4448dc9f2fc3f1460b16`.
After two identical REST position snapshots, the new paired-only executor merged
the pair:
`0xe6d14e6c92bc10a6df916353bbd093c4f6ca0f7e29e85846aebd8b9a7bc5e87d`.
Nonce advanced `5 -> 7`; a second inventory-only reconciliation returned
`HOLD_INVENTORY_FLAT`, with exactly `26 pUSD`, `0 YES`, `0 NO`, and zero REST
orders, trades, or positions.

**Redeem** (after resolution, winning tokens → pUSD):
```python
# Build redeemPositions(pUSD, 0x0, conditionId, [1,2]) against the routed adapter
# indexSets=[1,2] redeems both outcomes; only the winner produces payout
# No amount param — redeems your ENTIRE token balance
```

---

## Market resolution handling (for Phase 2)

1. Watch WebSocket Market channel for `market_resolved` event on markets being quoted
2. On resolution: **immediately cancel all resting orders** for that market (`cancel_market_orders`)
3. Redeem winning tokens via relayer batch
4. UMA oracle: 2-hour undisputed resolution; 4-6 days if disputed

---

## Rewards user endpoints (for /rewards and /pnl bot commands)

All require **L2 auth**.

```
GET /rewards/user                    earnings by date (param: startDate, endDate)
GET /rewards/user/percentages        {condition_id: percentage} — your % share of each pool
GET /rewards/user/total              total earnings across all markets
GET /rewards/user/markets            per-market earnings + config; filter by no_competition, only_open_orders
```

---

## Bridge (funding the wallet)

**Deposit** (any chain → pUSD on Polygon):
```
POST https://bridge.polymarket.com/deposit
{"address": "0xDepositWalletAddress"}
→ returns {evm, svm, btc, tvm} addresses; send USDC/USDC.e to evm address
```
USDC.e auto-wraps to pUSD. Min deposit per asset: check `GET /supported-assets`. Deposits >$50k: use third-party bridge (DeBridge, Across).

**Withdraw** (pUSD → any chain):
```
POST https://bridge.polymarket.com/withdraw
{"address": "0x...", "toChainId": "1", "toTokenAddress": "0x...", "recipientAddr": "0x..."}
→ returns bridge addresses; send pUSD to the returned evm address
```
Withdrawals are free (Polymarket side). Uniswap v3 pool used for USDC conversion — if pool exhausted, break into smaller amounts.

**Track status**: `GET https://bridge.polymarket.com/status/{address}`

---

## Auth quick reference

**L1** (private key, EIP-712): create/derive CLOB API keys.
**L2** (HMAC-SHA256 with API key/secret/passphrase): all trading endpoints.

L2 headers: `POLY_ADDRESS`, `POLY_SIGNATURE`, `POLY_TIMESTAMP`, `POLY_API_KEY`, `POLY_PASSPHRASE`

API key derivation is deterministic from the private key + nonce. **Save the nonce** — without it, lost L2 creds require creating new ones (no recovery).

```python
temp = ClobClient(host, key=private_key, chain_id=137)
creds = temp.create_or_derive_api_key()  # idempotent for default nonce
```

---

## Fees

- **Maker base fee**: `maker_base_fee` bps (from market object; varies per market)
- **Maker Rebates**: separate program funded by taker fees, paid daily in pUSD. Check: `GET /rebates/current` (no auth needed).
- **Taker Rebates**: 7 tiers (Bronze→Obsidian) by 30-day weighted volume — only relevant if taking.
- **Geopolitics markets**: `feesEnabled=false` → fee-free but **also no LP rewards** — filter these out in the quoter.

---

## Key model — REOPENED (session signer is not order-only)

> **SECURITY CORRECTION 2026-07-18:** the earlier Variant B text below is
> historical and MUST NOT be implemented. L2 CLOB credentials authenticate API
> requests but cannot create a new order signature. The Deposit Wallet session
> signer discovered in the deployed contract is time-limited and revocable, but
> it is not scoped to orders, markets, token IDs, prices, sizes, or spend limits.

The deployed Deposit Wallet ABI and verified implementation expose
`authorizeSessionSigner(address,uint256)`, `revokeSessionSigner(address)`,
`revokeSessionSignerEmergency(address)`, and
`sessionSignerAuthorizedUntil(address)`. An owner-signed wallet self-call grants
or normally revokes a signer; authorization expires at `validUntil`. A session
signer cannot call the Deposit Wallet itself, so it cannot authorize another
signer, transfer ownership, or upgrade the wallet. Emergency owner revocation is
also available after the wallet pause/timelock path.

That self-call restriction is **not a funds policy**. An authorized session signer
may sign a Deposit Wallet `Batch` containing arbitrary external target calls. It
can therefore call pUSD `transfer` or CTF transfer methods directly and move wallet
assets while its grant is active. The same key can also sign wrapped POLY_1271 CLOB
orders. Possession of the session private key must consequently be treated as
temporary custodial control over the entire Deposit Wallet balance, not as an
order-only permission.

Builder code is only public order attribution. Builder/Relayer credentials only
authenticate builder/relayer requests. CLOB key/secret/passphrase only provide L2
HMAC authentication. None of those three replaces the EIP-712 order signer.

Allowed next architectures, pending an explicit owner decision:

1. **Self-hosted remote signer (preferred non-custodial):** each user runs their
   own policy signer continuously; our server sends bounded unsigned intents and
   never receives a private/session key.
2. **Finite pre-signed order bundles:** the user signs exact token/price/size/
   expiry orders client-side; our server may only post/cancel those payloads.
   Repricing flexibility is limited and aggregate wallet exposure still needs a
   dedicated low-balance wallet.
3. **Hosted time-limited session signer:** fully autonomous, but custodial during
   the grant. This requires explicit owner approval plus per-user isolated wallets,
   strict balance caps, short expiry, independent key custody/policy enforcement,
   revocation UX, incident response, and legal review. It is authorized only for
   the owner-account-first implementation described below.

### Owner decision and implementation status (2026-07-18)

The owner explicitly selected option 3 for an owner-account-first beta and
accepted that the service has temporary custodial control while the grant is
active. This does not authorize an unbounded or shared-wallet implementation.

Implemented foundation (authorization path currently blocked):

- `phase2/session_signer.py`: server-side key generation, Fernet encryption,
  Deposit Wallet self-call proposals for `authorizeSessionSigner` / revoke,
  authoritative Polygon TTL and pUSD-balance checks, and a hard 24-hour TTL.
- `phase2/session_clob.py`: creates a CLOB V2 client only after the on-chain gate;
  the cryptographic key is the authorized session signer while `funder`, order
  maker, and order signer remain the connected user's Deposit Wallet.
- `phase2_session_signers` schema v6: one isolated signer record per Telegram
  account; public reads never return ciphertext.
- Owner-only `/paid` Telegram panel: generate internally (never paste a private
  key into Telegram) and select 1/6/24-hour TTL and $30/$50/$100 wallet cap.
  The authorize control is disabled because the public Builder relayer rejects
  the required Deposit Wallet self-call with `authorizeSessionSigner not
  allowed`.
- `Dockerfile.paid` / `docker-compose.paid.yml`: combined Helsinki image so the
  bot and signer stay on one host. Migration completed 2026-07-18; DigitalOcean
  polling is stopped and CI now deploys only to Helsinki.

Owner-only isolated-wallet update (2026-07-18, historical): the generated test owner was
imported into Turnkey and the raw CLOB order-signing path now selects
`PHASE2_SIGNER_BACKEND=turnkey`. Two policies allow only policy-visible EIP-712
POLY_1271 orders for the fixed test Deposit Wallet, the standard or neg-risk V2
exchange, Polygon chain 137, and at most 25,000,000 raw units per order side.
Auto-merge remains fail-closed because these policies intentionally do not
authorize arbitrary Deposit Wallet batches.

The deployed Deposit Wallet requires authorization to be an owner-signed
self-call through its Factory. The Factory's `proxy` function is operator-only,
so the owner cannot bypass the relayer with a direct Polygon transaction. As of
2026-07-18 neither official public relayer SDK exposes a separate supported
session-grant endpoint. The first live attempt was rejected before execution;
on-chain authorization remained zero and no funds moved. Do not re-enable this
button unless Polymarket documents or ships a supported grant mechanism.

Creating/importing a signer does **not** start trading. The owner-only Telegram
control plane now keeps trading PAUSED by default and uses this explicit flow:

1. Scan stores only the current owner-visible candidates. A Farm button appears
   only when the market matches the owner's active Telegram filters (including
   max min-shares), clears the B+ / expected-payout floor, and fits the separate
   server safety ceilings `PHASE2_MAX_FARM_SHARES` and
   `PHASE2_MAX_FARM_CAPITAL_USD` (both default to 200 for the owner pilot).
2. Selecting Farm resolves fresh YES/NO token routing and runs the real public
   quoter in paper mode. No signer is loaded and no order is posted.
3. A one-time nonce confirmation shows the market, per-side size, capital cap,
   rating floor, and expected-daily floor. Only the owner chat can confirm.
4. The bot starts an isolated `owner_quoter --mode session` process. It requires
   both live confirmation phrases injected for that child only; they are not
   stored in the server env.
5. The existing safety core establishes market/user WebSockets and REST
   heartbeat before signing, batch-posts both GTC legs with `postOnly`, checks
   scoring after `moas`, reprices only after clean cancellation/reconciliation,
   and stops at the hard reprice-cycle limit.
6. The shared detector re-evaluates the selected condition. Two consecutive
   checks below B / $1 expected daily (or a stricter user filter captured at
   confirmation) signal a guarded stop. Telegram Stop uses the same path.
7. SIGINT/SIGTERM maps to `PULL_OPERATOR_STOP`, then cancellation and two stable
   reconciliation snapshots. The owner receives a final PAUSED/ERROR message.

The first real owner test on 2026-07-18 proved both 20-share legs scoring after
30 seconds, heartbeat continuity, zero fills, full cancellation, and the full
26 pUSD collateral balance restored. General-user enablement remains separate.

### Owner pilot withdrawal and order-isolation update (2026-07-18)

After the isolated-wallet quote test, the exact 26 pUSD balance was withdrawn
through a Deposit Wallet `WALLET` batch and Polymarket Bridge to native Polygon
USDC. The batch was confirmed and the bridge completed. The implementation is
`phase2/bridge_withdraw.py`; it pins the bridge address and the exact 26 pUSD
amount for that one recovery operation. The earlier PROXY relay attempt failed
without moving pUSD and is retained only as audit history.

All normal farm cancellation remains ID-scoped: the quoter records the two
acknowledged order IDs and cancels only those IDs. Unknown orders stop recovery
without being cancelled. The legacy owner-spike `cancel_all()` fallback was
removed.

However, Polymarket's REST heartbeat is account-wide. If it lapses, the CLOB
dead-man switch can cancel manual orders on the same account even though the
bot never sent a cancellation for them. Consequently, the current owner pilot
requires zero pre-existing orders and forbids placing manual orders on that
account while a farm session is running. General-user auto-farming must use a
dedicated farming wallet/account before it can coexist with personal manual
orders. See `docs/phase2-owner-pilot-2026-07-18.md` for the full record.

Confirmed fill handling: when a bot-owned BUY fill is confirmed by REST
reconciliation, the farm does not reprice. It cancels the remaining farm legs,
then posts a separate post-only **SELL** for the same token, size, and exact
confirmed purchase price. The order is persisted and kept alive with a
heartbeat for at most `PHASE2_BREAK_EVEN_EXIT_HOLD_SEC` (default 600 seconds).
It never sells below that price. A rejected, unverified, or timed-out exit is
cancelled fail-closed and leaves the position visible to the owner for a manual
decision; it must never silently sell at a worse price.

Main-account Safe path (implemented fail-closed on 2026-07-18): the owner's
connected EVM signer `0xc469...B5bD5` is publicly confirmed as the sole owner
of Polymarket Safe/funder `0x2c4c...d057`. This account is not the test Deposit
Wallet: it uses `PHASE2_WALLET_KIND=safe`, `signatureType=2`, Safe as
`maker`/funder, and the EOA as `signer`. As of 2026-07-27 the production path
uses `PHASE2_SIGNER_BACKEND=local`: the owner EOA key is held only in a
root-owned `0600` file on Helsinki and mounted read-only at
`/run/secrets/owner-eoa.key`. The process refuses to start if the file is not
an absolute regular file with mode `0600`, or if the derived EOA differs from
`PHASE2_OWNER_EOA`. A read-only authenticated CLOB collateral preflight passed
before the switch. The key is never committed, placed in Telegram, SQLite,
`.env`, or a container environment variable.

This is deliberately custodial: anyone with host-root access can use the
owner's one-of-one Safe owner key. General-user onboarding must not reuse this
design. The legacy Turnkey/one-time-import path is retained only as historical
reference and must not be treated as the active production signer.

For every later user, funds and rewards remain in that user's own Deposit Wallet.
There is no shared project bankroll. Each user needs an isolated signer grant,
encrypted record, CLOB credentials, balance cap, positions, and kill switch.

General-user Phase 2 remains disabled until a separately designed, tested
architecture exists. The only live signing path is the explicitly opted-in
owner main-account local signer.

### Historical Variant B — invalidated

The user's **private key never reaches our server**. The whole quoter cycle
(place / cancel / reposition orders 24/7) runs on L2 API keys alone. The private
key is only needed for one-time setup the USER does themselves on polymarket.com:

- **Funding** the deposit wallet with pUSD.
- **Creating CLOB API keys** in the Builders tab — Polymarket's own onboarding
  deploys the deposit wallet and grants the approvals (letting the exchange move
  tokens when an order fills) as part of that flow. No action on our side.

The user then pastes key/secret/passphrase into the bot (`/wallet`); we store
them encrypted (Fernet/KMS), never logged. **Merge/redeem** (cashing out winning
tokens post-resolution) is NOT part of reward farming and not in the quoter loop
— the user does it themselves when they want (or via Polymarket's own
**"Auto-redeem wins"** toggle, see below), so no server-side private key for
auto-redeem is required. This keeps us cleanly in Вариант Б.

## Onboarding — confirmed live (2026-07-08, fresh test account walkthrough)

This resolves the S1 open question from `PHASE2_BUILD_PLAN.md`: **does order
placement need a private key on our side?** Verified by walking a brand-new
(non-Builder) Polymarket account through the real UI, screenshots reviewed
step by step. Answer: **no** — the private key is used by the USER, in their
own wallet, in exactly 3 one-time steps, and never touches our server.

**Step-by-step (exact UI flow, confirmed live):**

1. **Settings → Builders.** A fresh account shows "You don't have a builder
   profile yet." + a name field + **Create Builder Profile** button. Entering
   any name and clicking creates the profile **instantly** — no application,
   no approval wait, no vetting. This is a required naming step, not a gated
   program. Result: a Builder page identical in structure to an established
   one (own deterministic `Address` — "Do not send funds to this address, For
   API use only" — `Builder code`, 0% Maker/Taker Fee Rate by default, and an
   empty **API keys** section).
2. Clicking **"+ Create New"** under API keys opens an **"Enable Trading"**
   modal with exactly three rows, each its own one-time wallet-signed action:
   - **Deploy Wallet** → button *Deploy* — "Deploy a smart contract wallet to
     enable trading." Matches `relayer.deploy_deposit_wallet()` above.
   - **Enable Trading** → button *Sign* — **"Sign a message to generate your
     API keys."** This is the L1 step from §Auth quick reference below
     ("L1... create/derive CLOB API keys") — ONE signature, ONE time, and it
     is what *produces* the L2 key/secret/passphrase. Confirms: order signing
     itself does not need a fresh wallet signature — placing/cancelling orders
     afterward runs purely on the resulting L2 creds (matches "L2... all
     trading endpoints" in §Auth quick reference).
   - **Approve Tokens** → button *Sign* — "Approve token spending for
     trading." This is the WALLET-batch approval (§Token approvals above).
     Confirmed one-time and **not per-market**: conditional tokens for ALL
     markets share one ERC-1155 contract (`CTF`), so `setApprovalForAll`
     covers every current and future market at once; the pUSD ERC-20
     allowance likewise isn't market-scoped. No approval step is ever needed
     again when a new reward-eligible market appears.
   - The modal never mentions bridge/withdrawal at all — trading capability
     (this flow) and withdrawal capability (`bridge.polymarket.com`, entirely
     separate) are architecturally distinct flows the UI itself keeps apart.
3. Only after all three are done does clicking "+ Create New" again yield the
   actual credentials — a **"View API Details"** modal showing exactly three
   fields: **`apiKey`, `secret`, `passphrase`** (confirmed live; maps 1:1 to
   `ApiCreds(api_key, api_secret, api_passphrase)`). Two hard UX facts from
   that modal, both of which the bot's `/wallet` flow MUST account for:
   - ⚠️ **"Save these keys now — you won't be able to see them again!"** The
     secret/passphrase are shown ONCE. If the user loses them they must
     Create New (issuing a fresh key). `/wallet` must tell the user to copy
     all three immediately, at creation.
   - ⚠️ **"Never share your key... If it leaks, Polymarket may disable it."**
     Keys have a lifecycle (the list shows `Status: ACTIVE`). So (a) store
     encrypted, never log, never expose — as planned; and (b) the quoter must
     handle a **disabled/revoked key** gracefully (detect the auth failure →
     cancel that user's orders, pause them, notify — do NOT spin on errors).
4. **Settings → Trading → "Auto-redeem wins"** — confirmed present (and
   togglable) on the same fresh account: "Automatically redeem your winnings
   from markets when they close. One-time approval, always on." Recommend the
   bot's `/wallet` onboarding message tell the user to enable this once — it
   fully replaces any need for our bot (or the user manually) to redeem.

**Net effect:** the `/wallet` onboarding message to write for users is exactly
this 4-step sequence (Create Builder Profile → the 3-signature Enable Trading
modal → copy the resulting API keys → optionally enable Auto-redeem wins),
plus "paste key/secret/passphrase below." Nothing here is guessed — all 4
screens were seen live on a throwaway test account.

## Open questions before Phase 2 starts (owner must decide)

1. **Start capital** — how much pUSD to deploy for initial tests
2. **Risk limits** — max capital per market, max total exposure, stop-loss threshold
