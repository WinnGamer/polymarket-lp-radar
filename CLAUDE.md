# CLAUDE.md

Context for any AI coding agent (Claude Code, etc.) picking up this repo. Read this first.

## What this project is

**polymarket-lp-radar** — a 24/7 detector + (later) auto-farmer for Polymarket **Liquidity Provider (LP) rewards**, controlled through a **Telegram bot**.

Two product tiers:
- **Free (detector/alerts):** continuously scans ALL Polymarket markets that have an active LP reward pool, applies the user's filters, and sends Telegram alerts when a market is worth providing liquidity on. The user places limit orders manually. **No wallet keys touched — read-only public API.**
- **Paid (auto + AI):** the bot itself posts/repositions two-sided resting limit orders near the midpoint to farm rewards, with a risk manager, plus an **AI advisor** (user supplies their own LLM API key) that recommends what/where to quote.

Full spec, scoring math, architecture, and roadmap live in **`PLAN.md`** (written in Russian — the project owner is Russian-speaking). Read it.

## Current status (as of 2026-06-16)

- Repo scaffolded. `README.md`, `PLAN.md`, `prototype/scan.ts` exist.
- `prototype/scan.ts` is a working read-only TS script: sweeps all LP-reward markets via Gamma API, filters, prints top opportunities. Run: `npx tsx prototype/scan.ts`.
- **Next milestone = Free MVP (Phase 1 in PLAN.md):** Python scanner + filter engine + Telegram bot + alert dedup, deployed 24/7.
- Nothing else is built yet. No wallet, no quoter, no DB.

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
