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

All from the **public** Gamma API — no auth needed for the detector.

- Markets endpoint: `GET https://gamma-api.polymarket.com/markets?closed=false&limit=500&offset=N` (paginate with offset; CLOB alternative uses cursor and returns ~1000/page).
- Reward fields on each market object:
  - `clobRewards`: array of `{ rewardsDailyRate, startDate, endDate, ... }`. **Daily pool = sum of rewardsDailyRate for entries active today.** (e.g. WC-winner markets ~$976/day.)
  - `rewardsMinSize`: min order size in shares (e.g. 200) to qualify.
  - `rewardsMaxSpread`: max spread from midpoint in cents (e.g. 4.5) within which orders score.
  - `bestBid` / `bestAsk` / `spread`: for midpoint and price-range filters. midpoint = (bestBid+bestAsk)/2.
- A market is "LP-eligible" if it has an active `clobRewards` entry with `rewardsDailyRate > 0`.

## Scoring model (LP rewards)

Per-order quadratic score: `S(v,s) = ((v - s)/v)^2 * b` where v = market max_spread (cents), s = your order's spread from adjusted midpoint, b = in-game multiplier.
- Two-sided liquidity scores up to 3x single-sided (c = 3.0). On extreme prices (<0.10 or >0.90) two-sided is mandatory to score at all.
- Book sampled once/minute, 10,080 samples/epoch (week). Rewards paid daily at 00:00 UTC, pro-rata by your share of total score in each market.
- **Opportunity score for the detector** — implemented in `scanner.compute_rating` as a 0–100 blend of five components: **efficiency** (40%, est. daily ROI on the capital you post), **earning** (24%, the daily pool size = the prize), **share** (18%, your realistic cut given competition), **spread_room** (9%), **access** (9%, low entry cost, gated by real earnings). `efficiency` and `earning` are multiplied by a **horizon weight** (0→1 by time-to-close) so a fat pool expiring in hours scores near zero. Capital is modelled as ≈`min_size` dollars (two-sided quoting locks up ~size regardless of price). Weights are kept orthogonal — pool drives `earning`, competition drives `share` — so they aren't double-counted. Constants are unvalidated guesses pending outcome logging. Computing competition needs the orderbook (`https://clob.polymarket.com/book?token_id=...`).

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

## BUILD STATUS UPDATE (2026-06-16) — Free MVP detector is built

The Free detector is implemented in Python under `app/` and committed. Validated against live API (7,186 reward markets enumerated; filters + competition + scoring working).

- **Canonical market source = CLOB `GET /sampling-markets`** (cursor-paginated, next_cursor, ends at "LTE="). This is the full LP sector with reward config inline — use this, NOT a Gamma full-scan (Gamma caps limit at 100 and lacks a clean reward list). Each entry: `rewards.rates[].rewards_daily_rate`, `rewards.min_size`, `rewards.max_spread`, `tokens[].{token_id,outcome,price}`, `condition_id`, `market_slug`.
- Competition ("Comp.") = sum of resting share size within max_spread of the **live midpoint** `(bestBid+bestAsk)/2` from `GET /book?token_id=` (falls back to the snapshot Yes price only if one book side is empty). Surfaced on each card as three states: `N sh (live)` (measured), `low` (book fetched, ~nothing in zone), `n/a` (book not fetched — no live data, no made-up number shown). The rating internally uses `effective_competition`: measured + `min_size × ASSUMED_COMPETITORS` for a measured book, or `min_size × ASSUMED_COMPETITORS_UNKNOWN` (a higher, more cautious baseline) for n/a — not having looked isn't evidence of low competition, so n/a markets rank below otherwise-identical confirmed-empty ones. On top of that, `compute_rating` applies a flat `RATING_UNKNOWN_PENALTY` (≈0.80) haircut when competition is unknown, so an unmeasured market lands ~a tier below a measured peer (the user explicitly wanted n/a rated lower). That assumed number is never surfaced on the card. There is **no** user-facing competition *filter* — a `max_competition` threshold in shares made no sense against a card that mostly shows `low`/`n/a` rather than a number, and it barely bit (n/a/low always passed); it was removed. Competition still drives the rating; `scan` books in **two passes** so the markets actually shown rest on real data, not on the cautious n/a baseline: (1) `_ensure_competition` books the top `MAX_BOOKS_PER_SCAN` filtered candidates **by pool**; (2) after ranking, a second pass books any still-unmeasured markets in the top `MAX_BOOKS_PER_SCAN` **by rating** (the slice we actually display) then re-rates + re-sorts them. This fixes the case where a high-rated mid-pool market (e.g. a $300/day market rating B) was shown `n/a` because it ranked below the fat $976/day pools in the by-pool pass. Both passes land in the shared `comp_map`, benefiting every user that cycle.
- Modules: `app/config.py` (filters + presets + Term groups), `app/polymarket.py` (client + normalize), `app/scanner.py` (coarse filter + score + term/time-to-close), `app/db.py` (SQLite users/filters/alert dedup), `app/categories.py` (category map), `app/bot.py` (PTB handlers + inline-keyboard panel + run_repeating alert job), `app/main.py`.
- Bot commands: /start /menu /scan /filters /set <key> <value> /presets /pause /resume /help. Presets: low-bankroll, balanced, high-pool.
- Filters (`config.Filters`): min_lp_pool, max_spread, max_min_shares, min_price, max_price, **min_rating** (hide markets below a tier: off/38/52/66/80 = D/C/B/A/S, default off), **min_hours_to_close** (optional close floor, default off), **term** (duration group: soon/short/medium/long/open — see `config.TERMS`), category, **top_n** (how many results to show: 5/10/15/20, default 5), **alert_interval_sec** (per-user digest cadence: 5m/15m/30m/1h/3h/6h, default 30m — 5m floor since the shared market cache only refreshes every ~SCAN_INTERVAL_SEC), enabled. Each opportunity card shows time-to-close (⏳/♾).
- Panel structure (kept shallow, ≤2 levels): the **main menu** is Scan now / Filters · Presets / 🔔 Alerts / Help. The **Filters** screen holds only the common knobs (min pool, 💵 Price band [opens a sub-screen], min rating, Term, Category, Top N) plus an **⚙️ Advanced** sub-screen (max_spread, max_min_shares, min_hours_to_close) and a **💵 Price band** sub-screen (min/max price steppers). Notifications live in their own **🔔 Alerts** screen (on/off toggle + ⏱ alert_interval_sec stepper) reached from the main menu — they are NOT on the Filters screen. All steppers share `_stepper_row` and emit `f:<key>:<±>`; after a step, `_show_filter_screen` re-renders the screen the key belongs to via the `_FILTER_SCREEN` map (keys not in the map default to the Filters screen). The toggle emits `act:toggle:alerts`; the main-menu Alerts button navigates (`menu:alerts`), it no longer toggles in place. `_filters_text` summarises Advanced + Alerts values inline so full state is visible without entering the sub-screens.
- Scan UX: results carry a compact action keyboard (`_scan_actions_kb`: 🔄 Scan again / 🎛 Filters / 🏠 Menu). Both `🔄 Scan again` (`act:rescan`) and the panel `🔍 Scan` button (`act:scan`) edit the SAME message in place (refresh the top by rating) — only typed `/scan` posts a fresh message via `_do_scan`. Result count = `f.top_n`; enrich head scales via `_enrich_head(top_n)=max(25, top_n*2)` so dedupe still yields N distinct events.
- Alert UX = **per-user digest board** (no more per-cycle flood). `alert_job` ticks every `ALERT_JOB_TICK_SEC` (60s) but acts for a user only once their `alert_interval_sec` has elapsed (gated via the `alert_state` table: `msg_id`, `last_ts`, `sig`). Each user has **one self-updating board message**: a quiet refresh (same set, just figures moved) **edits it in place** (no new message, no ping — the control panel stays put); a genuinely new/changed market (`should_alert_many`: cooldown elapsed OR pool moved ≥25%) **re-posts** the board (delete old + send fresh) so it pings and sits at the bottom. `_board_sig` skips no-op edits. Dedup is **batched** per board: `should_alert_many` (one `SELECT … IN (…)`) + `mark_alerted_many` (one `executemany`) replace the old per-market query loop that opened a fresh SQLite connection per market (~`2×top_n` connections/user/cycle → 2; measured ~15× faster on the read). Forbidden (user blocked bot) auto-pauses as before, now inside `_post_board`.
- **Board dismiss button.** The alert board carries a single inline `🗑 Delete` button (`_board_actions_kb`, callback `board:del`): it deletes the board message and nulls its `msg_id` in `alert_state` so the next tick posts a fresh board instead of editing a deleted message. Controls live on the panel / commands (`/menu`, `/scan`, `/filters`), not attached to every alert — an earlier experiment that pinned a persistent reply bar and a full Scan/Filters/Menu row under the board was reverted as clutter.
- Perf: `scanner` keeps a shared module-level market cache (refreshed once per ~scan interval, shared across users); a manual scan reuses it if younger than `SCAN_FRESH_MIN_AGE_SEC` (no per-tap full sweep). `Polymarket.event_info` (Gamma event title/slug) is TTL-cached `EVENT_INFO_TTL_SEC`. Orderbooks are fetched in one **batched `POST /books`** call (`Polymarket.get_books`, chunked by `BOOKS_BATCH_SIZE`, chunks bounded-concurrent by `BOOK_CONCURRENCY`) — `_gather_competition` pulls all books at once then measures the in-zone size locally per market. This collapsed the old per-market `GET /book` loop (measured live: 40 markets = 40 requests / ~1.4s → **1 request / ~0.06s**, same coverage). `competition_in_zone(m, book=…)` accepts a pre-fetched book to skip the round-trip; left unset it still fetches a single book. `scripts/bench_books.py` reproduces the before/after.
- Access gate: invite-only. `/start <code>` claims an invite code; `ADMIN_CHAT_ID` bypasses the gate and unlocks `/admin invite|revoke|users`. `MAX_USERS` caps the beta. Admin replies carry a 🗑 Delete button.
- Deploy: Docker + docker-compose (restart: always), live 24/7 on the DigitalOcean droplet. See `DEPLOY.md`. Needs `TELEGRAM_BOT_TOKEN` (+ `ADMIN_CHAT_ID` for admin) in .env.
- NOT yet done: multi-language UI (bot text is English); the paid quoter/AI tiers (Phases 2-3 in PLAN.md).
