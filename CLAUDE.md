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
- **Opportunity score for the detector** — implemented in `scanner.compute_rating` as a 0–100 blend of five components: **efficiency** (40%, est. daily ROI on the capital you post), **earning** (24%, the daily pool size = the prize), **share** (18%, your realistic cut given competition), **spread_room** (9%), **access** (9%, low entry cost, gated by real earnings). `efficiency` and `earning` are multiplied by a **horizon weight** (0→1 by time-to-close) so a fat pool expiring in hours scores near zero. Capital is modelled as ≈`min_size` dollars (two-sided quoting locks up ~size regardless of price). Weights are kept orthogonal — pool drives `earning`, competition drives `share` — so they aren't double-counted. On top of the blend a **payout gate** (`scanner.payout_gate`) multiplies the whole score by 0→1: it's 0 when realistic `est_daily` is at/under `MIN_PAYOUT_PER_DAY` ($1, Polymarket's payout floor — below it you're paid $0) and ramps to full credit by `PAYOUT_FULL_MULT × floor` ($3), so a fat pool split among a crowd that nets you <$1/day correctly scores ~0 and sinks. A second multiplier, **price centrality** (`scanner.price_quality`), then haircuts the score as the outcome price departs 0.50: a coin-flip (~50/50) market keeps full credit, while extreme-priced markets (a cheap <0.10 longshot or a >0.90 near-certainty) are penalised — they force mandatory two-sided quoting just to score, carry sharper adverse-selection/gap risk, and sit close to the 0/1 boundary where a resolution gap wipes a resting position. The haircut is symmetric (0.05 and 0.95 are equally extreme) and quadratic (gentle near the centre, steep at the edges): with defaults `PRICE_EXTREME_PENALTY=0.35`/`PRICE_EXTREME_POW=2`, a 0.50 market keeps 1.00× while a 0.05/0.95 market drops to ~0.72× — enough to sink an extreme market roughly a tier below an otherwise-identical coin-flip. Note this is the ONLY place price enters the rating: capital is still modelled as ≈`min_size` regardless of price (two-sided quoting). Constants are unvalidated guesses pending outcome logging. Computing competition needs the orderbook (`https://clob.polymarket.com/book?token_id=...`).

## Recommended stack (see PLAN.md §5)

Python core: `py-clob-client-v2` + Gamma REST, `python-telegram-bot` v21+, FastAPI control API, PostgreSQL + SQLAlchemy, APScheduler for the scan loop, Docker for 24/7 VPS deploy. (Prototype is TS only because it was the fastest way to validate the API.)

**For Phase 2 (PAID quoter) — full implementation reference is in `PAID_PHASE.md`.** Covers: wallet type (POLY_1271 deposit wallet), Python SDKs (`py-clob-client-v2` + `py-builder-relayer-client`), gasless relayer, GTC order strategy, heartbeat (CRITICAL), tick_size_change (CRITICAL), cancel endpoints, builder code attribution, CTF split/merge/redeem, market resolution handling, bridge deposit/withdraw, contract addresses, and all L1/L2 auth details.

**`PAID_PHASE_API_DETAILS.md`** is the companion real-time-loop reference, pulled verbatim from docs.polymarket.com (2026-06-20): exact WebSocket URLs + subscribe payloads + event schemas, the **dual heartbeat** (WS `PING` every 10s on the socket AND REST `POST /heartbeats` to keep orders alive — two separate mechanisms), rate limits (we're far under), the tick grid (0.1/0.01/0.001/0.0001), the full reward-scoring math (S(v,s), c=3.0, size-cutoff-adjusted midpoint, single-sided scores at 1/3 only in [0.10,0.90], 10080 samples/epoch, $1/day floor), the complete error-code taxonomy split into transient (425/429/503-modes → backoff) vs terminal (tick/size/balance → fix the order), `postOnly:true` to guarantee maker status, and matching-engine restart handling (425 + 2-min post-only window). Feasibility/risk verdict is in `PAID_PHASE_FEASIBILITY.md`.

## Hard rules / cautions

- **Detector stays read-only.** Never add wallet/key handling to the Free path.
- **Paid tier is market-making with real adverse-selection risk.** Reward pool != profit. Build it cautiously, test on tiny capital first.
- **Key model is DECIDED — Вариант Б, CLOB API keys** (PLAN.md §9, `PAID_PHASE.md` §"Key model"). The user's **private key never reaches our server**; the whole quoter cycle (place/cancel/reposition) runs on L2 CLOB API keys alone, which can trade but **cannot withdraw funds**. One-time setup (fund deposit wallet, create API keys → Polymarket auto-deploys the wallet + grants approvals) is done by the user on polymarket.com. merge/redeem is out of the quoter loop (user does it). Store API keys encrypted (Fernet/KMS), never logged. **Never store or accept the raw private key.**
- Owner hosts the 24/7 process themselves (VPS). Code is built here; deployment is theirs.

## Open questions for the owner (PLAN.md §11)

Start capital for paid tests; risk limits (max per market / total exposure / stop-loss / kill-switch); monetization (Telegram Stars / crypto / Stripe). (Key model is already decided — Вариант Б, see above.)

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
- These are NOT needed for the detector. When the PAID phase starts, each user provides their own CLOB API creds (key/secret/passphrase) created on polymarket.com — never the raw private key (key model = Вариант Б, see Hard rules above). Do not hardcode or commit any keys.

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
- **Confirmed (2026-06-19) against live `/sampling-markets`:** each entry ALSO carries `tags` (a plain **list of strings**, e.g. `["Sports","world cup","Soccer"]` — not objects; 1000/1000 on the first page) and `end_date_iso` (ISO8601, populated on ~84% of markets, 839/1000). So `categorize()` (Category filter) and `_parse_end`/Term + horizon weighting work on real data — they are NOT silently broken. Markets with no `end_date_iso` (≈16%) get `end_date=0` → treated as "unknown", which only matches the open-ended Term group and skips the min-close filter. Don't re-investigate this as a bug.
- Competition ("Comp.") = sum of resting share size within max_spread of the **live midpoint** `(bestBid+bestAsk)/2` from `GET /book?token_id=` (falls back to the snapshot Yes price only if one book side is empty). Surfaced on each card as three states: `N sh (live)` (measured), `low` (book fetched, ~nothing in zone), `n/a` (book not fetched — no live data, no made-up number shown). The rating internally uses `effective_competition`: measured + `min_size × ASSUMED_COMPETITORS` (3) for a measured book with resting size, `min_size × ASSUMED_COMPETITORS_ZERO` (5) for a measured-**empty** book (the "None" cards — an empty/wide book is suspicious, so it gets more assumed hidden competition than a healthy "Low" book but less than an unseen one), or `min_size × ASSUMED_COMPETITORS_UNKNOWN` (6, the most cautious baseline) for n/a — not having looked isn't evidence of low competition. These three baselines deliberately order the competition levels **Low > None > Mild > Medium > High > Intense**: an empty book keeps its low-competition credit (beats Mild/Medium/High) but sits just behind a confirmed-live Low rather than topping the chart (which the raw `comp=0 → capture-everything` math would otherwise do). n/a additionally takes the flat penalty below. On top of that, `compute_rating` applies a flat `RATING_UNKNOWN_PENALTY` (≈0.80) haircut when competition is unknown, so an unmeasured market lands ~a tier below a measured peer (the user explicitly wanted n/a rated lower). That assumed number is never surfaced on the card. There **is** a user-facing competition *filter* — **`max_competition`** (a stepper on the Filters screen: off / None / Low / Mild / Medium / High, `Filters.max_competition` ordinal 0–5, default off). It's a **label-based ceiling**, not the old shares-based threshold (which made no sense against a card that shows `Low`/`n/a` rather than a number and barely bit — that version was removed). `scanner.passes_competition` maps each market's `display_competition` label to a crowdedness ordinal (None<Low<Mild<Medium<High<Intense) and keeps only markets at/below the pick; **`n/a` (unmeasured) markets are excluded whenever the filter is on** (an unfetched book can't confirm "uncrowded", and the two-pass measurement means the displayed top slice is always measured, so this drops mostly markets we'd never show anyway). Note the filter's crowdedness order (None first) differs from the *rating's* desirability order (Low>None) — different axes: the filter is "how much liquidity is resting", the rating is "how good an LP play". The filter runs LAST in `scan`/`filter_opportunities`, after the two-pass book measurement. Separately, each card also shows the **live top-of-book spread** (`book_spread` = best_ask−best_bid from the same fetch, rendered as `↔ book N¢`) — the ACTUAL market spread a taker crosses, distinct from the reward `max_spread` (the eligible zone). This now feeds a third rating multiplier, the **dislocated-book guard** (`scanner.book_spread_quality`): a grossly wide measured spread crushes the score (full credit while ≤ `BOOK_SPREAD_OK_CENTS` (8¢), ramping to `BOOK_SPREAD_MAX_PENALTY` (0.30×) by `BOOK_SPREAD_BAD_CENTS` (30¢)). This catches the **effectively-resolved-but-still-open trap**: Polymarket keeps a market's reward program running until formal on-chain (UMA) close, so a decided outcome can sit open with a live pool while the losing side's bids collapse toward 0 — a fat pool + near-zero competition that would otherwise rate A, but quoting it means a resting fill right before resolution wipes to 0. The guard only applies to a **measured two-sided** book; a one-sided/unfetched book (`book_spread` None) is untouched (one-sidedness is handled by `book_state`, not penalised). The card also flags `↔ book N¢ ⚠️` once the spread crosses `BOOK_SPREAD_WARN_CENTS` (15¢). A **one-sided book** has no two-sided spread, so instead of hiding the field we label the resting side via `book_state` (`polymarket.book_state`: two_sided / bid_only / ask_only / empty): `↔ bid-only` / `↔ ask-only` when only one side has orders (a thin market — the empty side has no demand/supply, exactly the case Polymarket's own UI misleadingly renders as "Spread 0.0¢"), `↔ book —` when the book is measured-but-empty, and no `↔` field at all when the book wasn't fetched (n/a). `book_state` threads through the same competition-pass path as `book_spread` (set in `_gather_competition`, carried on `Market`/`Opportunity`, updated in both second passes). Competition still drives the rating; `scan` books in **two passes** so the markets actually shown rest on real data, not on the cautious n/a baseline: (1) `_ensure_competition` books the top `MAX_BOOKS_PER_SCAN` filtered candidates **by pool**; (2) after ranking, a second pass books any still-unmeasured markets in the top `MAX_BOOKS_PER_SCAN` **by rating** (the slice we actually display) then re-rates + re-sorts them. This fixes the case where a high-rated mid-pool market (e.g. a $300/day market rating B) was shown `n/a` because it ranked below the fat $976/day pools in the by-pool pass. Both passes land in the shared `comp_map`, benefiting every user that cycle.
- Modules: `app/config.py` (filters + presets + Term groups), `app/polymarket.py` (client + normalize), `app/scanner.py` (coarse filter + score + term/time-to-close), `app/db.py` (SQLite users/filters/alert dedup), `app/categories.py` (category map), `app/bot.py` (PTB handlers + inline-keyboard panel + run_repeating alert job), `app/main.py`.
- Bot commands: /start /menu /scan /filters /set <key> <value> /presets /pause /resume /help. Presets: low-bankroll, balanced, high-pool.
- Filters (`config.Filters`): min_lp_pool, max_spread, max_min_shares, min_price, max_price, **min_rating** (hide markets below a tier: off/38/52/66/80 = D/C/B/A/S, default off), **min_hours_to_close** (optional close floor, default off), **min_expected_payout** (drop markets whose realistic est_daily is below this $/day: off/1/2/5/10/25/50/100, default off — a stepper on the single flat Filters screen; mirrors Polymarket's $1/day payout floor), **max_competition** (competition ceiling: off/None/Low/Mild/Medium/High, ordinal 0–5, default off — label-based, hides markets crowdier than the pick AND unmeasured n/a markets; see the competition paragraph above), **term** (duration group: soon/short/medium/long/open — see `config.TERMS`), category, **top_n** (how many results to show: 5/10/15/20, default 5), **alert_interval_sec** (per-user digest cadence: 5m/15m/30m/1h/3h/6h, default 30m — 5m floor since the shared market cache only refreshes every ~SCAN_INTERVAL_SEC), enabled. Each opportunity card shows time-to-close (⏳/♾).
- Panel structure (kept shallow, ≤2 levels): the **main menu** is Scan now / Filters · Presets / 🔔 Alerts / Help. The **Filters** screen is now a **single flat list of steppers** — min pool, min payout, max_spread, max_min_shares, min/max price, min rating, Top N — plus **Term** and **Category** buttons that open a picker list (those are the only sub-screens, because they're lists rather than a numeric ladder). The earlier ⚙️ Advanced and 💵 Price band sub-screens were removed (too few controls to justify the extra tap). `min_hours_to_close` lives on the **Term** picker screen. Notifications live in their own **🔔 Alerts** screen (on/off toggle + ⏱ alert_interval_sec stepper) reached from the main menu — they are NOT on the Filters screen. All steppers share `_stepper_row` and emit `f:<key>:<±>`; after a step, `_show_filter_screen` re-renders the screen the key belongs to via the `_FILTER_SCREEN` map (only `min_hours_to_close`→term and `alert_interval_sec`→alerts; everything else defaults to the flat Filters screen). The toggle emits `act:toggle:alerts`; the main-menu Alerts button navigates (`menu:alerts`), it no longer toggles in place. `_filters_text` summarises all knobs + Alerts values inline.
- Scan UX: results carry a compact action keyboard (`_scan_actions_kb`: 🔄 Scan again / 🎛 Filters / 🏠 Menu). Both `🔄 Scan again` (`act:rescan`) and the panel `🔍 Scan` button (`act:scan`) edit the SAME message in place (refresh the top by rating) — only typed `/scan` posts a fresh message via `_do_scan`. Result count = `f.top_n`; enrich head scales via `_enrich_head(top_n)=max(25, top_n*2)` so dedupe still yields N distinct events.
- Alert UX = **per-user digest board** (no more per-cycle flood). `alert_job` ticks every `ALERT_JOB_TICK_SEC` (60s) but acts for a user only once their `alert_interval_sec` has elapsed (gated via the `alert_state` table: `msg_id`, `last_ts`, `sig`). **Rating is computed once per tick, not per user:** the job first collects the due users, then calls `scanner.scan_rated(pm)` ONCE (builds + rates every market on the shared cache, memoised per cache generation via `_rated_opps`/`_rated_opps_gen`), and each due user only runs `scanner.filter_opportunities(all_rated, f)` — a pure O(N) list filter (no API calls, no re-rating) mirroring `coarse_pass` + the min_rating/min_expected_payout gates. So per-tick rating cost is O(markets) regardless of user count (was O(markets×users) when each user called `scan(pm, f)`). Interactive `/scan` still uses `scan_fresh`→`scan(pm, f)` (per-user coarse filter + its own book pass) for freshest data. Each user has **one self-updating board message**: a quiet refresh (same set, just figures moved) **edits it in place** (no new message, no ping — the control panel stays put); a genuinely new/changed market (`should_alert_many`: cooldown elapsed OR pool moved ≥25%) **re-posts** the board (delete old + send fresh) so it pings and sits at the bottom. `_board_sig` skips no-op edits. Dedup is **batched** per board: `should_alert_many` (one `SELECT … IN (…)`) + `mark_alerted_many` (one `executemany`) replace the old per-market query loop that opened a fresh SQLite connection per market (~`2×top_n` connections/user/cycle → 2; measured ~15× faster on the read). Forbidden (user blocked bot) auto-pauses as before, now inside `_post_board`.
- **Board dismiss button.** The alert board carries a single inline `🗑 Delete` button (`_board_actions_kb`, callback `board:del`): it deletes the board message and nulls its `msg_id` in `alert_state` so the next tick posts a fresh board instead of editing a deleted message. Controls live on the panel / commands (`/menu`, `/scan`, `/filters`), not attached to every alert — an earlier experiment that pinned a persistent reply bar and a full Scan/Filters/Menu row under the board was reverted as clutter.
- Perf: `scanner` keeps a shared module-level market cache (refreshed once per ~scan interval, shared across users); a manual scan reuses it if younger than `SCAN_FRESH_MIN_AGE_SEC` (no per-tap full sweep). `Polymarket.event_info` (Gamma event title/slug) is TTL-cached `EVENT_INFO_TTL_SEC`. Orderbooks are fetched in one **batched `POST /books`** call (`Polymarket.get_books`, chunked by `BOOKS_BATCH_SIZE`, chunks bounded-concurrent by `BOOK_CONCURRENCY`) — `_gather_competition` pulls all books at once then measures the in-zone size locally per market. This collapsed the old per-market `GET /book` loop (measured live: 40 markets = 40 requests / ~1.4s → **1 request / ~0.06s**, same coverage). `competition_in_zone(m, book=…)` accepts a pre-fetched book to skip the round-trip; left unset it still fetches a single book. `scripts/bench_books.py` reproduces the before/after.
- Access gate: invite-only. `/start <code>` claims an invite code; `ADMIN_CHAT_ID` bypasses the gate and unlocks `/admin invite|revoke|users`. `MAX_USERS` caps the beta. Admin replies carry a 🗑 Delete button.
- Deploy: Docker + docker-compose (restart: always), live 24/7 on the DigitalOcean droplet. See `DEPLOY.md` and the DEPLOYMENT & CI/CD section below. Needs `TELEGRAM_BOT_TOKEN` (+ `ADMIN_CHAT_ID` for admin) in .env.
- NOT yet done: multi-language UI (bot text is English); the paid quoter/AI tiers (Phases 2-3 in PLAN.md).

## DEPLOYMENT & CI/CD (2026-06-19) — live + automated

The bot runs 24/7 on a DigitalOcean droplet, and **push-to-`main` auto-deploys**. Full runbook in `DEPLOY.md`; this is the orientation map.

- **Pipeline:** `git push` → merge to `main` → GitHub Actions (`.github/workflows/deploy.yml`, `appleboy/ssh-action`) SSHes into the droplet and runs `git pull origin main` + `docker compose up -d --build` + `docker image prune -f`. No `compose down` first (a broken build leaves the running bot up). `script_stop: true` — any command failing turns the run **red** (see the bug below).
- **Droplet:** `142.93.167.190`, repo cloned at **`/opt/lp-radar`**, runs via `docker compose` (`restart: always`). Owner hosts it; no direct shell access from the build agent.
- **Two auth legs, both required** (this bit us — see below):
  1. **Actions → droplet** (to run the deploy): SSH key. GitHub repo secrets `DO_HOST`, `DO_USER` (`root`), `DO_SSH_KEY` (private half; public half in the droplet's `~/.ssh/authorized_keys`). Plus `TELEGRAM_BOT_TOKEN` secret (kept for reference; the live token lives in the droplet `.env`).
  2. **Droplet → GitHub** (for `git pull` of a **private** repo): a **read-only deploy key** on the droplet (`~/.ssh/gh_repo`, public half added under repo Settings → Deploy keys), with the droplet's `origin` remote switched to SSH (`git@github.com:WinnGamer/polymarket-lp-radar.git`) via `~/.ssh/config`.
- **`.env` lives ONLY on the droplet** and is never touched by the deploy (the workflow does NOT write it). Keys in use: `TELEGRAM_BOT_TOKEN`, `DB_PATH=/data/lpradar.db`, `SCAN_INTERVAL_SEC`, `ALERT_COOLDOWN_SEC`, `POOL_CHANGE_REALERT`, `MAX_BOOKS_PER_SCAN`, `ADMIN_CHAT_ID`, `MAX_USERS`. (Values are not committed anywhere.)
- **Healthcheck / liveness:** `heartbeat_job` (in `bot.py`) rewrites `/data/heartbeat` every `HEARTBEAT_INTERVAL_SEC` (60s); the docker-compose `healthcheck` flags the container **unhealthy** if that file goes stale (>180s), catching a hung event loop that `restart: always` alone misses. `HEARTBEAT_FILE=/data/heartbeat` is set in the `Dockerfile`; the job is a no-op when the env var is unset (local/dev/tests).
- **State persistence:** the SQLite DB (users/filters/alert state/scan_log) lives in the named Docker volume `lpradar-data` mounted at `/data` — survives `compose down`/rebuild/reboot.
- **Verify after a deploy** (on the droplet): `git -C /opt/lp-radar log --oneline -1` (HEAD = latest `main`), `docker ps` (STATUS shows `(healthy)` after ~90s), `docker compose exec -T lp-radar cat /data/heartbeat`.

**Two bugs we hit and fixed (don't reintroduce):**
1. **Silent no-op deploys.** The droplet's `git pull` was failing (private repo, no creds) but `appleboy/ssh-action` swallowed the error and the run still went green — the server sat on a stale commit for several "successful" deploys. Fix = the read-only deploy key (leg 2 above) + `script_stop: true` so a failed pull is now loud/red.
2. **`.env` clobbering.** An early `deploy.yml` rewrote `.env` with only `TELEGRAM_BOT_TOKEN`, wiping the other 6 keys. Fix = the deploy never writes `.env`; it's managed on the server.

**Note for the AI agent doing the pushing:** the in-session git proxy in this remote environment is broken, so `git push` and the GitHub MCP tools don't work here. Pushes/PRs/merges go via a **classic PAT** (scopes `repo` + `workflow`) the owner supplies — stored in `~/.git-credentials` (so `git push` and `curl` to the API work without re-pasting it). It is **session-scoped and ephemeral** (gone when the container is reclaimed; a fresh session needs it again) and tied to the owner's token (rotating/deleting it revokes access). **Never commit a token value** (PAT or bot token) into the repo.
