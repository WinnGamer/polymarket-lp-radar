# CLAUDE.md

Context for any AI coding agent (Claude Code, etc.) picking up this repo. Read this first.

## What this project is

**polymarket-lp-radar** — a 24/7 detector + (later) auto-farmer for Polymarket **Liquidity Provider (LP) rewards**, controlled through a **Telegram bot**.

Two product tiers:
- **Free (detector/alerts):** continuously scans ALL Polymarket markets that have an active LP reward pool, applies the user's filters, and sends Telegram alerts when a market is worth providing liquidity on. The user places limit orders manually. **No wallet keys touched — read-only public API.**
- **Paid (auto + AI):** the bot itself posts/repositions two-sided resting limit orders near the midpoint to farm rewards, with a risk manager, plus an **AI advisor** (user supplies their own LLM API key) that recommends what/where to quote.

Full spec, scoring math, architecture, and roadmap live in **`PLAN.md`** (written in Russian — the project owner is Russian-speaking). Read it.

## Current status (as of 2026-06-16)

- **Free MVP (Phase 1) is BUILT and DEPLOYED 24/7** on a DigitalOcean droplet via Docker. Python scanner + filter engine + Telegram bot + alert dedup are live.
- Implementation lives under `app/` (see the BUILD STATUS UPDATE section at the bottom for the module map). Test suite under `tests/` (run `python3.12 -m pytest tests/ -q`).
- `prototype/scan.ts` is a **legacy** read-only TS validation script (sweeps LP-reward markets, prints top opportunities). Superseded by the Python `app/` — kept only for reference; safe to ignore/remove.
- NOT built yet: the paid auto-quoter and AI advisor tiers (Phases 2–3 in PLAN.md). No wallet/key handling anywhere.

## Verified API facts (don't re-discover these)

No auth needed for the detector — all endpoints are public.

- **Markets endpoint used by the detector:** CLOB `GET /sampling-markets` (cursor-paginated, active reward config inline — see BUILD STATUS UPDATE below). Gamma `GET /markets` is NOT used by the code: it caps `limit` at 100 and lacks reward fields. Documented here for reference only.
- Reward fields on each market object (Gamma naming, mirrored in CLOB `/sampling-markets`):
  - `clobRewards`: array of `{ rewardsDailyRate, startDate, endDate, ... }`. **Daily pool = sum of rewardsDailyRate for entries active today.** (e.g. WC-winner markets ~$976/day.)
  - `rewardsMinSize`: min order size in shares (e.g. 200) to qualify.
  - `rewardsMaxSpread`: max spread from midpoint in cents (e.g. 4.5) within which orders score.
  - `bestBid` / `bestAsk` / `spread`: for midpoint and price-range filters. midpoint = (bestBid+bestAsk)/2.
- A market is "LP-eligible" if it has an active `clobRewards` entry with `rewardsDailyRate > 0`.

## Scoring model (LP rewards)

Per-order quadratic score: `S(v,s) = ((v - s)/v)^2 * b` where v = market max_spread (cents), s = your order's spread from adjusted midpoint, b = in-game multiplier.
- Two-sided liquidity scores up to 3x single-sided (c = 3.0). On extreme prices (<0.10 or >0.90) two-sided is mandatory to score at all.
- Book sampled once/minute, 10,080 samples/epoch (week). Rewards paid daily at 00:00 UTC, pro-rata by your share of total score in each market.
- **Opportunity score for the detector** ≈ dailyPool / (liquidity already in reward zone + your capital) × fit. Big pool + low existing competition = high score. Computing competition needs the orderbook (`https://clob.polymarket.com/book?token_id=...`).

## Recommended stack (see PLAN.md §5)

Python core: `py-clob-client` + Gamma REST, `python-telegram-bot` v21+, FastAPI control API, PostgreSQL + SQLAlchemy, APScheduler for the scan loop, Docker for 24/7 VPS deploy. (Prototype is TS only because it was the fastest way to validate the API.)

## Hard rules / cautions

- **Detector stays read-only.** Never add wallet/key handling to the Free path.
- **Paid tier is market-making with real adverse-selection risk.** Reward pool != profit. Build it cautiously, test on tiny capital first.
- **Custodial vs non-custodial is unresolved** (see PLAN.md §9/§11). Do not implement custodial key storage without an explicit decision from the owner — strongly prefer non-custodial.
- Owner hosts the 24/7 process themselves (VPS). Code is built here; deployment is theirs.

## Open questions for the owner (PLAN.md §11)

Start capital for paid tests; custodial vs non-custodial; deploy target; monetization (Telegram Stars / crypto / Stripe).

## Polymarket API map (3 separate APIs)

- **Gamma** `https://gamma-api.polymarket.com` — markets, events, tags, search, public profiles. Fully public.
- **Data** `https://data-api.polymarket.com` — user positions, trades, activity, leaderboards, builder analytics. Fully public.
- **CLOB** `https://clob.polymarket.com` — orderbook, prices, midpoints, spreads, AND order placement/cancel. Public read endpoints; **trading endpoints need L2 auth** (API key/secret/passphrase derived from wallet).
- Bridge `https://bridge.polymarket.com` — deposits/withdrawals (proxy of fun.xyz).

Auth docs: https://docs.polymarket.com/api-reference/authentication — only needed for the PAID quoter, never the detector.

## Reward-specific endpoints (use these for the detector instead of hand-filtering Gamma)

- `GET` **current active rewards configurations** — /api-reference/rewards/get-current-active-rewards-configurations
- `GET` **multiple markets with rewards** — /api-reference/rewards/get-multiple-markets-with-rewards (ready-made list of reward-eligible markets + config: max_spread, min_size, daily rate)
- `GET` **raw rewards for a specific market** — /api-reference/rewards/get-raw-rewards-for-a-specific-market
- `GET` **order scoring status** — /api-reference/trade/get-order-scoring-status (is a given order currently scoring? key sanity check for the PAID quoter)
- `GET` **earnings for user by date** / **reward percentages for user** — for the bot's /rewards and /pnl views

## Other useful endpoints

- Orderbook: `GET https://clob.polymarket.com/book?token_id=...` (single) or `POST /books` (batch) — for the competition pass.
- Midpoint/spread: `GET /midpoint`, `GET /spread` — cheaper than full book when you only need the center.
- Orders (PAID): `POST /order`, `POST /orders` (batch), `DELETE` cancel single/multiple/all/by-market, `POST /heartbeat`.
- WebSocket: Market channel (orderbook stream), User channel (your orders/fills), Sports channel.

## Owner's Polymarket account (for the PAID phase only)

- Owner has a Polymarket Builder profile (builder name: winngamer) with a Builder code and CLOB API keys already created in the Builders tab.
- These are NOT needed for the detector. When the PAID phase starts, the owner will provide fresh CLOB API creds (key/secret/passphrase) and decide custodial vs non-custodial. Do not hardcode or commit any keys.

## Confirmed: Polymarket's own Rewards UI column model (mirror these as the detector's filters)

The official Rewards tab (polymarket.com -> Rewards) exposes exactly the fields our detector filters on. Build the filter schema 1:1 with these:

| UI column | Meaning | Filter type |
|---|---|---|
| Max Spread | reward-eligible spread from midpoint, e.g. ±4c | market filter (`rewardsMaxSpread`) |
| Min Shares | min order size to qualify, e.g. 20 | market filter (`rewardsMinSize`) |
| Reward | size of the daily reward pool | market filter (`clobRewards[].rewardsDailyRate`) |
| Comp. | competition indicator (Polymarket computes this; low = good) | market filter / ranking signal |
| Price | outcome price (e.g. Up 50c / Down 50c) | market filter (price_range) |
| Earnings | the logged-in user's current earnings on that market | personal, needs user address (PAID/bot /rewards) |
| Percent | the user's % share of that market's pool | personal, needs user address |

Notes:
- Earnings + Percent are per-user (require the wallet address) — they map to the Data/Rewards user-earnings endpoints, used by the bot's /rewards and /pnl, not the detector sweep.
- "Comp." confirms Polymarket itself surfaces a competition metric; replicate it (orderbook liquidity in the reward zone) or read it where exposed. Low competition + decent pool = the detector's highest-score signal.
- The daily "<Asset> Up or Down on <date>?" markets are a recurring low-competition, low-pool (Reward=1) segment — good fit for low-bankroll users; the detector should surface these.

## BUILD STATUS UPDATE (2026-06-17) — Free MVP detector is built

The Free detector is implemented in Python under `app/` and committed. Validated against live API (7,186 reward markets enumerated; filters + competition + scoring working).

- **Canonical market source = CLOB `GET /sampling-markets`** (cursor-paginated, next_cursor, ends at "LTE="). This is the full LP sector with reward config inline — use this, NOT a Gamma full-scan (Gamma caps limit at 100 and lacks a clean reward list). Each entry: `rewards.rates[].rewards_daily_rate`, `rewards.min_size`, `rewards.max_spread`, `tokens[].{token_id,outcome,price}`, `condition_id`, `market_slug`.
- Competition ("Comp.") = sum of resting share size within max_spread of the Yes price, via `GET /book?token_id=`.
- Modules: `app/config.py` (filters + presets + Term groups), `app/polymarket.py` (client + normalize), `app/scanner.py` (coarse filter + score + term/time-to-close), `app/db.py` (SQLite users/filters/alert dedup), `app/categories.py` (category map), `app/bot.py` (PTB handlers + inline-keyboard panel + run_repeating alert job), `app/main.py`.
- Bot commands: /start /menu /scan /filters /set <key> <value> /presets /pause /resume /help. Presets: low-bankroll, balanced, high-pool.
- Filters (`config.Filters`): min_lp_pool, max_spread, **min_min_shares** (shares floor, 0=off) / **max_min_shares** (shares ceiling), min_price, max_price, max_competition, **term** (duration group: soon/short/medium/long/open — see `config.TERMS`), category, **top_n** (how many results to show: 5/10/15/20, default 5), enabled. Each opportunity card shows time-to-close (⏳/♾).
- Scan UX: results carry a compact action keyboard (`_scan_actions_kb`: 🔄 Scan again / 🎛 Filters / 🏠 Menu). All bot views (main, filters, presets, help, scan) share a single tracked "panel" message per user (`bot_data["panels"][chat_id]`); `_show_panel` edits it in place and updates the pointer, so the chat never fills with stale control messages. `🔄 Scan again` (`act:rescan`) re-runs the scan into the same message. `/scan` and the panel Scan button also reuse the tracked panel via `_do_scan` (send new only if no panel exists yet). Result count = `f.top_n`; enrich head scales via `_enrich_head(top_n)=max(50, top_n*5)` so dedupe still yields N distinct events. Alert logic unchanged (re-alert on cooldown OR pool move — old stable markets intentionally still surface).
- Deploy: Docker + docker-compose (restart: always). See `DEPLOY.md` for the DigitalOcean path. Needs only TELEGRAM_BOT_TOKEN in .env.
- NOT yet done: actual deployment to the droplet; multi-language UI (bot text is English); the paid quoter/AI tiers (Phases 2-3 in PLAN.md).
