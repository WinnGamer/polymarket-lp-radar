# Polymarket LP Rewards Bot — Plan and Roadmap

> **Historical planning document.** Owner-only LP auto-farming is implemented. See the [current status](../../README.md#status) and [owner pilot record](../phase2-owner-pilot-2026-07-18.md) for the running design. Earlier checklists and Option B assumptions predate the current signer.

_June 16, 2026_

## 0. What we are building

A Telegram bot for farming **Liquidity Rewards** on Polymarket, developed in stages.

- **Current beta (Phase 1)** — market scanner and alerts. The bot monitors markets matching each user's filters and flags earning opportunities. Users place their own limit orders manually. Read-only, no transactions. Access by invite code.
- **Production (after beta)** — the same service with access limited to paying subscribers.
- **Phase 2 (later, subject to a separate decision)** — automatic quoting. The bot places and adjusts limit orders near the midpoint. **AI market analysis** uses each user's own LLM API key. Market making carries real adverse selection risk.

The realistic goal for Phase 2 is a positive net return = rewards − losses on fills − fees.

---

## 1. How LP Rewards work

- **Resting limit orders** earn rewards. Fills fall under the separate Maker Rebates program.
- The book is sampled **once a minute**, giving **10,080 samples per epoch** (one week). Makers receive payouts directly at their addresses daily at midnight UTC.
- Each market sets `max_spread` (v, in cents) and `min_size` (cutoff).

### Scoring formula

Score for one order under the quadratic rule

$$
S(v, s) = \left(\frac{v - s}{v}\right)^2 \cdot b
$$

- `v` — market-defined maximum distance from the midpoint in cents
- `s` — distance of your order from the adjusted midpoint
- `b` — in-game multiplier for live events such as sports

Scores increase quadratically as orders approach the midpoint. At the `max_spread` boundary the score approaches zero.

### Two-sided liquidity

The two book sides are `Q_one` and `Q_two` (bids and asks accounting for complementary YES/NO positions).

- **Midpoint in [0.10, 0.90]** — one-sided quotes qualify with a divisor of c (c = 3.0).
  `Q_min = max( min(Q_one, Q_two), max(Q_one/c, Q_two/c) )`
- **Midpoint in [0, 0.10) or (0.90, 1.0]** — only two-sided liquidity counts.
  `Q_min = min(Q_one, Q_two)`

**Two-sided orders can score up to 3× as much.** At extreme probabilities one-sided quotes score zero.

### Reward allocation

1. `Q_normal` = your `Q_min` / sum of all makers' `Q_min` in that sample.
2. `Q_epoch` = sum of `Q_normal` across all 10,080 samples.
3. `Q_final` = `Q_epoch` / sum of all makers' `Q_epoch`. Multiply this by the market's reward pool.

Rewards are **proportional** to your share of the market's total score. More competitors and capital in the market reduce your share.

---

## 2. Product stages and monetization

| Feature | **Beta (current)** | **Production alerts** | **Phase 2 automation** |
|---|---|---|---|
| Filtered market scans | ✅ | ✅ | ✅ |
| Opportunity alerts | ✅ | ✅ | ✅ |
| Access | invite code (free) | paid subscription | paid subscription |
| Automatic order placement | ❌ | ❌ | ✅ |
| AI analysis and recommendations | ❌ | ❌ | ✅ (Phase 3, user's own LLM API key) |
| Risk manager | ❌ | ❌ | ✅ |
| Rewards/PnL dashboard | ❌ | ❌ | ✅ (only with auto-farming, §6.1) |
| Wallet or order access | no (read-only) | no (read-only) | yes (CLOB API keys) |

**Architectural implications** — beta and production alerts only read the order book and send notifications. They never handle private keys. Phase 2 requires CLOB API keys (see §9). The shared `Scanner` and `Notifier` modules are live. `Quoter` joins in Phase 2 and `AI Advisor` in Phase 3 (see §8).

### Agreed monetization strategy

**Access is private, with a limited number of seats.**

- **Beta** — free invite codes, manually managed.
- **Production** — paid subscription. Limiting seats reduces competition among users with identical filters in the same markets, preserving each user's reward share and the value of alerts while limiting alpha decay (see Risks).
- There will be no open free tier. Restricted access is the core business model and serves no acquisition funnel.

Payment options include Telegram Stars, crypto and Stripe.

---

## 3. Market filters in both versions of the bot

Users choose which markets interest them. The scanner applies these filters to each market.

| Filter | Meaning | Example |
|---|---|---|
| `min_shares` | Minimum limit order size in shares for farming to qualify or make sense | ≥ 100 |
| `min_lp_pool` | Minimum daily market reward pool | ≥ $1 |
| `max_spread` | Maximum acceptable market `max_spread` (a tighter spread means tougher competition but lower holding costs) | ≤ 3¢ |
| `price_range` | Share or outcome price range, critical to capital risk | 0.05–0.15 (low-bankroll) |
| `min_reward_per_capital` | Estimated yield = pool × expected share / required capital | configurable |
| `max_competition` ✅ (v2, label-based) | Cap by card label (off / None / Low / Mild / Medium / High). The old count threshold was meaningless because cards show labels. The new filter hides markets above the chosen level and unmeasured n/a markets. | ≤ Low |
| (optional) `min_rating` ✅ | Hide markets below the quality tier (off/C/B/A/S = 0/38/52/66/80) | ≥ B (52) |
| (optional) `category` | Market topic (sports, politics, crypto…) | sports |
| `term` ✅ | Time to close (single choice) ⚡<6h / 📅≤3d / 🗓3–14d / 📆2 weeks–2 months / ♾>2 months or undated | medium |
| (optional) `min_hours_to_close` ✅ | Hard minimum time to close (0 = off) | ≥ 24h |
| `top_n` ✅ | Number of top results to display (5/10/15/20) | 5 |

> ✅ means implemented and deployed in the Free MVP. `term` is the primary time control. The Term screen stepper sets the precise `min_hours_to_close` floor (off by default). Buttons cover every setting, so `/set` was removed. Also implemented are `min_expected_payout` (minimum realistic $/day) and `alert_interval_sec` (board refresh interval on the Alerts screen). `top_n` sets the list size for /scan and alerts. Every card shows time to close (⏳/♾) and live book spread (↔). Results include 🔄 Scan again / 🎛 Filters / 🏠 Menu. Scan again refreshes the list in place.

**Why share price matters** — outcome price affects capital risk (at 0.95 the market gaps to 0/1 on resolution, with higher adverse selection), so `price_range` remains a filter. The rating no longer uses price to estimate *required capital*. LP rewards favor quoting **both sides** near the midpoint and require it at extreme prices. A Yes+No pair always costs $1, so quoting `size` shares on both sides locks roughly `size` dollars regardless of price. The old `shares × price` formula severely understated capital for cheap outcomes and inflated their ratings. Capital now approximates `size`.

Each user can save multiple filter presets such as “low bankroll”, “live sports” and “safe”.

---

## 4. Architecture

```
┌─────────────────┐      commands/status      ┌──────────────────┐
│  Telegram Bot   │  <───────────────────────> │   Control API    │
│   (interface)   │                            │  (FastAPI)       │
└─────────────────┘                            └────────┬─────────┘
                                                        │
                              ┌─────────────────────────┼───────────────────────┐
                              │                         │                       │
                     ┌────────▼────────┐      ┌─────────▼────────┐    ┌─────────▼────────┐
                     │  Market Scanner │      │  Quoter (PAID)   │    │  AI Advisor      │
                     │  + Notifier     │      │  + Risk Manager  │    │  (PAID, user's   │
                     │  (FREE+PAID)    │      │                  │    │   LLM key)       │
                     └────────┬────────┘      └────────┬─────────┘    └──────────────────┘
                              │                        │
                   ┌──────────▼────────────────────────▼──────────┐   ┌──────────────────┐
                   │      Polymarket CLOB / Gamma API              │   │   PostgreSQL     │
                   │  REST + WebSocket (orderbook/post/cancel)     │   │  users, filters, │
                   └───────────────────────┬───────────────────────┘   │  orders, rewards │
                                           │                            └──────────────────┘
                                ┌──────────▼───────────┐
                                │  Polygon wallet (PAID) │
                                │  USDC + signing key    │
                                └────────────────────────┘
```

### Components

**A. Market Scanner + Notifier (all stages)**
- Every N minutes, fetch CLOB `/sampling-markets` (cursor pagination, inline reward configuration), apply user filters and estimate competition from liquidity already within `max_spread` via `/book`.
- Send a Telegram notification when a market passes the filters for the first time. Deduplicate alerts to avoid spam.
- ✅ Implemented and deployed.

**B. Quoter + Risk Manager (Phase 2)**
- Monitor the order book via WebSocket, maintain two-sided limit orders within `max_spread` and reprice when the midpoint moves.
- The Risk Manager enforces per-market and total capital limits, controls YES/NO inventory imbalance, stops on drawdown and provides a kill switch.

Key risk management techniques designed and ready for implementation

- **Midpoint repricing.** Subscribe to the WebSocket Market channel. When the midpoint shifts, cancel old quotes and place new ones around the updated midpoint to stay inside `max_spread` and keep earning points.
- **Pull on signal.** Withdraw all quotes preemptively on a volume spike or a large order in the book. Matching is atomic, so the bot must withdraw before an incoming taker order hits.
- **Two-sided quotes and inventory rebalancing.** Quote both bid and ask near mid. If inventory skews too far toward YES, shift quotes to encourage offsetting fills. Aim for near-zero inventory.
- **Two modes.** Follow gradual book drift by repricing. Withdraw entirely on a sudden jump or informed flow.

**C. AI Advisor (Phase 3)**

Each user supplies their own LLM API key. This keeps request costs off the bot owner's account, avoids exhausting a shared quota, simplifies legal arrangements and lets users select a model within budget.

The bot lists providers and explains how to obtain a key.
- Claude (Anthropic) — console.anthropic.com
- GPT-4o (OpenAI) — platform.openai.com
- Gemini (Google) — aistudio.google.com

The user selects a provider and enters a key. Store it encrypted and never log it.

AI inputs include the market question, current YES/NO prices, midpoint, volume, competition, time to close, category and `book_spread` (actual order book spread).

**Two output modes** share one prompt. Users choose between them.
1. **Brief analysis** — 2–4 sentences on the event, key factors, whether and on which side to provide liquidity, and confidence.
2. **AI fair value estimate** — after its own analysis, the model expresses outcome probabilities as prices, e.g. **`YES 60¢ / NO 40¢`**. Users compare this independent estimate with market prices from the API to spot potential mispricing (edge) and assess which side may be safer to quote.

**A predefined prompt is required.** For precise, parseable output, use a structured template with (a) a system role specifying a prediction market analyst who relies only on supplied data and general knowledge and never invents post-training events, (b) market data and (c) a strict response format. Require brief analysis followed by `FAIR: YES <n>¢ / NO <100-n>¢` and `CONFIDENCE: low|medium|high` so the bot can extract figures by regex and display them separately. Draft template

```
System: You analyze Polymarket prediction markets. Estimate ONLY
the outcome probability using the supplied data and general knowledge.
Never invent events after your training cutoff. If evidence is limited,
say so and lower your confidence.

User:
Market: "{question}"
Category: {category}   Time to close: {time_to_close}
Current market price: YES {price_yes}¢ / NO {price_no}¢
Book spread: {book_spread}¢   Daily reward pool: ${pool}
Competition in the reward zone: {competition}

Task:
1) Brief analysis (2–4 sentences) of key factors and whether to provide liquidity.
2) Your INDEPENDENT fair price estimate (do not copy the market price).

Use exactly this format:
<analysis>
FAIR: YES <n>¢ / NO <100-n>¢
CONFIDENCE: low|medium|high
```

**Important disclaimer.** Responses, especially `FAIR:`, depend on the chosen model, training cutoff and knowledge. Models will give different numbers. Label the result “your selected model's opinion”. State next to it that users are responsible for choosing the model and deciding how much to trust its estimates. We only format requests and parse responses.

Commands include `/aikey` (link a key), `/advice <market>` (brief analysis) and `/fair <market>` (AI fair YES/NO prices only).

**D. Polymarket integration**
- `py-clob-client-v2` (Python). REST handles order creation and cancellation, balances and reward history. WS provides real-time order books, statuses and fills.
- L2 authentication uses an API key/secret/passphrase derived from the wallet private key (paid only).

**E. Telegram Bot + Control API**
- The bot provides the UI and talks to the Control API, which calls Scanner/Quoter/Advisor.

**F. Storage**
- PostgreSQL stores users, plans, filter profiles, orders, fills, rewards and PnL. Encrypt keys and credentials (see Security).

**G. Infrastructure**
- A 24/7 VPS runs the quoter and scanner continuously. Docker Compose runs api + bot + scanner + quoter + postgres. Logs and alerts go to Telegram.

---

## 5. Recommended stack

| Layer | Current beta | Phase 2 |
|---|---|---|
| Core language | **Python** | Python |
| Telegram | `python-telegram-bot` v21+ | same |
| Control API | integrated into the bot | FastAPI (separate process) |
| Database | **SQLite** (easy deployment) | **PostgreSQL** + SQLAlchemy |
| Scheduler | APScheduler | APScheduler / Celery |
| Secret encryption | — (no keys) | Fernet / KMS (users' CLOB API keys) |
| Deployment | Docker + VPS ✅ | Docker Compose (api+bot+scanner+quoter+postgres) |
| Wallet | unnecessary | Polygon, USDC |

(All-TypeScript alternative using `clob-client-v2` + `Telegraf`.)

---

## 6. Telegram bot commands

| Command | Plan | Action |
|---|---|---|
| `/start <code>` | all | Register with an invite code during beta |
| `/filters` | all | Configure min_shares, min_lp_pool, max_spread, price_range… |
| `/presets` | all | Saved filter profiles (low bankroll / sports / safe) |
| `/scan` | all | Show markets currently passing the filters |
| alerts | all | Push “Market X offers earning opportunities” when filters match |
| `/admin invite` | admin | Generate an invite code |
| `/admin revoke <code>` | admin | Revoke a code or user access |
| — *Phase 2* — | | |
| `/wallet` | P2 | Link CLOB API keys (orders only, no wallet private key) |
| `/aikey` | P3 | Link your LLM API key |
| `/farm add <market>` | P2 | Start auto-quoting a market |
| `/farm stop <market>` | P2 | Stop quoting |
| `/rewards` | P2 | Accumulated rewards by wallet address (read-only Data API). Ship with auto-farming, when bot earnings become relevant |
| `/earnings` | P2 | **Live LP rewards today** by market and pool share %. Ship with auto-farming |
| `/advice <market>` | P3 | Brief AI market analysis (whether to provide liquidity, side, confidence) |
| `/fair <market>` | P3 | Independent AI estimate of fair YES/NO prices for comparison with the market (see §4C) |
| `/positions` | P2 | YES/NO positions and inventory imbalance |
| `/pnl` | P2 | Net = rewards − fill losses − fees |
| `/panic` | P2 | Kill switch to cancel all orders and stop the engine |

### 6.1 LP Rewards earnings dashboard (`/rewards` + `/earnings`)

Mirror the **Earnings** and **Percent** columns from the official Rewards tab on
polymarket.com in Telegram. Technically only the user's **public wallet
address** is needed. No private key or CLOB credentials. All reads use the
Data API.

**Product decision — ship the earnings dashboard in Phase 2.** Although
the free detector could support it with just an address, earnings become
meaningful when the bot farms automatically. Phase 2 onboarding already
collects the wallet address. Before auto-farming, users typically have
no open LP positions to generate nonzero figures. Therefore ship
`/rewards` and `/earnings` with the auto-quoter.

- **`/rewards`** — payout history with all-time and daily totals.
  Source — `GET data-api.polymarket.com/rewards/user?user=<address>`.
- **`/earnings`** — **today's accrued rewards, updated throughout the day**
  (Polymarket samples the book every minute and continually recalculates
  scores before the final 00:00 UTC total). Show each market and your pool share.
  Source — `GET .../rewards/user/markets?user=<address>`. Sample output

  ```
  🏆 LP rewards today (live)
  Bitcoin Up/Down · $4.20 · 8.5% of pool
  ESP vs KSA       · $12.80 · 3.1% of pool
  ──────────────
  Today's total: $17.00
  ```

- Phase 2 (auto-farming) can add “Today's total” to the alert board
  or `/positions` so users can track accrued earnings in chat.

**Keep these two mechanisms separate.**
- The **accrued amount comes directly from Polymarket** via the API.
  Use this actual figure for existing positions.
- The `S(v,s)` estimate in `scanner.compute_rating` is a **forecast** for
  the detector before entry (“you could earn ~$X/day here”). For open
  positions, use the actual API figure.

---

## 7. Quoter logic (paid, pseudocode)

```
for each target market:
    subscribe to order book (WS)
    on_book_update(book):
        mid = adjusted_midpoint(book)        # ignore dust orders
        v   = market.max_spread
        # (optional) AI Advisor suggests whether and on which side to quote
        target_spread = choose_spread(v, competition, inventory)
        desired_orders = {
            bid YES @ mid - target_spread, size = f(capital, inventory, price),
            ask YES @ mid + target_spread, size = f(capital, inventory, price),
        }
        diff = desired_orders vs open_orders
        cancel stale orders and place new ones in batches
    risk_check():
        if inventory_skew > limit: shift quotes to reduce inventory
        if daily_loss > stop: panic()
```

Free uses the same scan and sends alerts without placing orders.

The key paid tradeoff is that **quoting closer to the midpoint earns more points and increases fill probability** (adverse selection). Tuning `target_spread` and order size is the primary lever for profitability.

---

## 8. Phased roadmap

### Phase 0 — Preparation ✅ DONE
- [x] GitHub repository, Docker scaffold, SQLite, user and filter schema.

### Phase 1 — Detector and alerts (beta) ✅ DONE (2026-06-17)
- [x] Fetch markets and reward pools from CLOB `/sampling-markets`.
- [x] Filter engine (min_shares, min_lp_pool, max_spread, price_range, term, top_n) and presets.
- [x] Competition measurement (batched order books via `POST /books`), scoring and ranking.
- [x] Telegram bot with `/start`, `/filters`, `/presets`, `/scan`, alerts (self-updating board with deduplication) and panel UI.
- [x] Moved 24/7 deployment to Hetzner Helsinki (combined paid-capable Docker). Pushes to `main` deploy automatically. DigitalOcean is powered off and retained for rollback.
- [x] **Rating engine refined** with a five-component blend, checks ($1 payout floor, price centrality, dislocated book, zero volume), event deduplication, two-pass book measurement, `max_competition` filter and overlay (sponsored pool + `market_competitiveness` + `volume_24hr`, endpoint formats verified live 2026-07-07).

### Phase 1.5 — Access and closed beta
- [x] Invite codes in the `invite_codes` table, `/start <code>`, `/admin invite|revoke|users`, `MAX_USERS` cap. ✅ (production)
- [x] Liveness via heartbeat file and Docker health check (container becomes unhealthy on a hang). ✅
- [x] Admin crash/hang alerts via startup ping (`🟢 online` on every launch, unexpected ping implies restart) and external `scripts/watchdog.sh` (droplet cron sends 🔴 on stale heartbeat). ✅
- [ ] Paid subscription billing (Telegram Stars / crypto / Stripe) with automatic verification on each request. **Deferred until Phase 2 auto-farming is fully functional and stable** so users can pay for active farming. Model still open (§11).

### Phase 2 — Auto-quoter (requires a separate decision to start)

**Status on 2026-07-27.** The owner-only pilot is running in Helsinki.
The owner's primary Polymarket Safe uses a local file-backed EOA signer on
the server. The owner explicitly chose custody after exhausting the Turnkey
quota. The key stays out of Git, Telegram, SQLite, `.env` and container
environment variables. The bot takes explicit confirmation of a market
from Scan, places bounded two-sided post-only orders, maintains a heartbeat
and WebSocket, cancels only its own recorded IDs and stops quoting after
two consecutive checks below the profitability floor.
`Farm stats` records current reward pool share and confirmed daily Polymarket
earnings for future rating calibration. Before Phase 2 can open to other
users, signer onboarding, dedicated farming account isolation, revocation
and recovery must all be completed and tested.

> **See `PHASE2_BUILD_PLAN.md` for the detailed implementation plan** covering
> Stages 0→G from owner decisions through spikes, foundations, paper trading,
> minimal live trading, risk management, dashboards and Phase 3. Each item cites
> the imported Polymarket docs. The checklist below is a summary.

- [ ] `/wallet` accepts and encrypts user **CLOB API credentials** (key/secret/passphrase). Never collect the wallet private key.
- [ ] Quoter loop with small two-sided orders on one market (post/cancel via `py-clob-client-v2`).
- [ ] Risk manager v1 with capital cap, kill switch, `/panic` and order/fill logs. See §4 component B.
- [ ] Run one market for 24 hours and measure rewards against fills.
- [ ] Migrate from SQLite to PostgreSQL.
- [ ] Earnings dashboard with `/rewards` + `/earnings` (read-only Data API by wallet address) and `/pnl` for net earnings. Ship with auto-farming (§6.1).

### Phase 3 — AI Advisor and multiple markets (after Phase 2)
- [ ] `/aikey` with pluggable LLM providers and encrypted keys. `/advice` (brief analysis) + `/fair` (independent YES/NO valuation). See §4C for the prepared prompt.
- [ ] Concurrent markets, capital allocation and inventory management.
- [ ] Adaptive `target_spread` and `/positions`.

### Phase 4 — Scaling
- [ ] Monitoring, automatic restarts and dashboard. Scale capital once net results are positive.

---

## 9. Security

### Beta and production alerts (current)
- The bot is entirely read-only. No keys or transactions. Minimal liability.
- Invite codes are stored in plaintext in the database. Like promo codes, they are not inherently secret.

### Phase 2 — key model **REOPENED (2026-07-16)**

> Reviewing the official `py-clob-client-v2` invalidated the earlier conclusion below.
> CLOB/Builder `key/secret/passphrase` credentials provide L2 HMAC authentication
> but cannot sign a new order. Each new order requires an owner/private-key
> signer or a supported session signer. The historical Option B description
> below is obsolete. Only an owner-only test on a separate low-balance wallet
> is currently authorized. User access to Phase 2 stays closed pending
> verification of the session signer, its scope and revocation.

> **CONTRACT REVIEW RESULT (2026-07-18)** — the deployed Deposit Wallet supports
> session signer expiry and revocation but lacks restrictions on orders,
> markets, token IDs, price, size or spending. An active session signer can
> sign arbitrary external calls from the Deposit Wallet, including
> `pUSD.transfer` and CTF transfer methods. It cannot call the Deposit Wallet
> itself, so it cannot appoint a signer, change owners or upgrade the wallet.
> However, holding its private key still gives temporary custodial control
> over the entire Deposit Wallet balance. Builder codes, Builder/Relayer and CLOB L2
> credentials neither address this nor replace the EIP-712 signer for new orders.
>
> Models considered
> 1. User-hosted remote policy signer — preferred non-custodial option.
> 2. Finite sets of exact pre-signed orders — safer, with limited repricing.
> 3. Hosted time-limited session signer — only with explicit acceptance of custody
>    risk, a dedicated low-balance wallet per user, short TTL, balance cap,
>    revocation, key isolation, incident response and legal review.
>
> **Owner decision on 2026-07-18** — option 3 for a beta starting with the owner's
> account. Temporary custody risk explicitly accepted. Implemented an encrypted
> hosted session signer, on-chain TTL/revocation, balance cap, owner-only `/paid`
> and read-only CLOB preflight. Creating or authorizing a signer never starts
> trading. Until the quoter lifecycle, panic cancellation, watchdog and backups
> are integrated, only the owner may use a separate low-balance wallet.
> Future users must each have isolated signers, Deposit Wallets, CLOB credentials,
> positions and limits. There is no shared project wallet or bankroll.

### Historical Option B — disproved, do not implement

Users create separate CLOB API credentials (key/secret/passphrase) on the Polymarket Builders tab and enter them in the bot. Their wallet private key stays separate.

**Live UI verified on 2026-07-08 with a test account (see “Onboarding — confirmed live” in `PAID_PHASE.md`).** Go to Settings → Builders → Create Builder Profile (any name, instant) → API keys → Create New → “Enable Trading”. Users sign three times with their wallet (Deploy Wallet → “Sign a message to generate your API keys” → Approve Tokens). The key/secret/passphrase then appear. A single approval covers all markets via the shared CTF contract. Our server plays no role in this flow.

**Original arguments for greater safety than full custody**
- CLOB API keys can only place and cancel orders. **Withdrawals are impossible with them.**
- Even if keys leak, user funds remain safe. The worst case is unwanted orders users can cancel via Polymarket.
- Users can revoke keys directly on Polymarket at any time without the bot.
- The bot owner bears significantly less liability than with wallet custody.
- Users handle payouts themselves via merge/redeem or enable Polymarket's **Settings → Trading → “Auto-redeem wins”** toggle once (verified with a test account). Redemption then runs automatically without the bot.

**Stored on our side** — user CLOB API keys encrypted with Fernet/KMS. **Never logged.**

**Rejected options**
- Option A (wallet private key) permits withdrawals and carries maximum liability. We will not implement it.
- Option C (non-custodial, user signs manually) cannot operate autonomously 24/7 and is unsuitable for auto-quoting.

### General
- Encrypt users' LLM keys (Phase 2) and never log them.
- Audit logs, rate limiting and per-user process isolation.

---

## 10. Risks and caveats

- **Adverse selection** is the main threat to paid profitability. Orders near the midpoint fill as the market moves against you.
- **HFT competition** has absorbed easy rewards. Proportional payouts leave small shares in popular markets.
- **Reward pool ≠ profit** — deduct fill losses and gas. Net returns can be negative.
- **Custody of other people's funds or keys** (paid, custodial) is the project's main nontechnical risk.
- **Operations** — API outages, matching engine restarts and WS disconnects require reconnection and idempotency.
- **Regulation and geography** — check Polymarket availability in user jurisdictions and terms on bots and automated trading.
- **AI recommendations** can be wrong. Treat LLM output as advice without guarantees. A user disclaimer is required.
- **Alpha decay.** As more users apply identical filters to the same markets, individual reward shares shrink. Limited paid seats are the agreed primary way to protect product value.

---

## 11. Open questions

Resolved items include Free MVP ✅, deployment to Hetzner Helsinki ✅ and beta
invite codes ✅. **The signer model for user-facing Phase 2 is open again.**
The 2026-07-08 UI flow confirmed L2 credential issuance and approvals without
establishing delegated signing for future orders. Run the owner-only spike
first, then verify a scoped and revocable session signer.

**Outstanding decisions**
1. **Subscription mechanism.** Which should launch first — Telegram Stars, crypto or Stripe?
2. **Seat count.** How many users in beta and production? This determines how tightly to restrict access.
3. **Phase 2.** What active subscriber count or other criterion triggers the transition?
4. **Phase 2 starting capital.** This determines order sizes and the number of markets for initial tests.
5. **Phase 2 risk limits.** Maximum capital per market, total exposure, stop-loss and kill switch.

---

## Sources

- https://docs.polymarket.com/market-makers/liquidity-rewards
- https://docs.polymarket.com/market-makers/overview
- https://docs.polymarket.com/quickstart
