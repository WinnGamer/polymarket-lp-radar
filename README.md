# polymarket-lp-radar

24/7 detector that scans **all** Polymarket markets with an active LP-reward pool, scores each opportunity, and alerts you via Telegram. Public read-only API — **no wallet keys required**.

## What it does

1. **Full sweep** — paginates the CLOB `GET /sampling-markets` feed (the canonical LP-reward list), keeping markets with an active reward pool (`rewards.rates[].rewards_daily_rate > 0`).
2. **User filters** — per-user, mirror Polymarket's Rewards columns. The **Filters** screen is a single flat list of steppers (min daily pool, **min payout** $/day, **max competition** ceiling, max spread, max min-shares, price band, **min rating**, result count **Top N**); **duration (Term)** and **category** open a picker list, and **min time-to-close** sits on the Term screen. Notifications (on/off + **⏱ refresh cadence**) live in their own **🔔 Alerts** screen.
3. **Competition pass** — for markets passing coarse filters, pulls the orderbook (one batched `POST /books` call) and sums the resting size inside the reward zone (within `max_spread` of the **live midpoint**). Shown per card as a crowdedness label — `None / Low / Mild / Medium / High / Intense` (`n/a` when the book wasn't measured) — plus the **live top-of-book spread** (`↔ book N¢`, or `bid-only` / `ask-only` on a one-sided book).
4. **Opportunity score** — a 0–100 rating blending capital efficiency, pool size (the prize), your share vs competition, spread room, entry cost, and a direct priority for a lower **min-shares** requirement — multiplied by trap guards: markets closing soon are penalised, a **$1/day payout floor** (Polymarket pays nothing below it) crushes markets whose realistic cut nets under $1/day, ≈50/50 prices are favoured over extremes, and effectively-resolved / dislocated / barely-traded books are sunk. Tiers: S 🔥 / A 🟢 / B 🔵 / C 🟡 / D ⚪.
5. **Alerts** — a **single self-updating board** per user, deduped per event. Routine refreshes edit the same message in place (no flood, the control panel stays put); a genuinely new/changed market re-posts it so it pings. Cadence is per-user via the **⏱ Alert every** filter (5m–6h, default 30m).

## Status

**Live.** The Free detector runs 24/7 on Helsinki. Phase 2 has an owner-only,
file-backed local Safe signer and finite two-sided quote mechanics. The owner can
confirm a matching market from Scan and the bot farms it only while the
profitability floor remains met; it stops fail-closed and reconciles its own
recorded order IDs. A confirmed bot-owned fill receives a post-only break-even
SELL at the exact fill price; it is never automatically repriced below that
price. General-user farming and the AI tier remain disabled.

The detector is protected against unnecessary public API traffic: market and
reward data use TTL caches (Redis is optional), orderbooks are batched, and a
shared REST token bucket respects Polymarket `429 Retry-After` responses.
Active farming uses its WebSocket and authenticated reconciliation path rather
than detector cache data.

The owner-pilot decisions, live verification record, local-signer custody constraints,
withdrawal audit, and manual-order safety rule are recorded in
[`docs/phase2-owner-pilot-2026-07-18.md`](docs/phase2-owner-pilot-2026-07-18.md).

## Stack

- Python 3.12 core — `httpx` (Gamma + CLOB REST), async scanner
- `python-telegram-bot` v21 for the Telegram interface (inline-keyboard control panel)
- SQLite (`aiosqlite`) for users / filters / alert dedup state — persists in a Docker volume
- Docker + docker-compose (`restart: always`) for 24/7 VPS deployment

Redis is an internal optional shared cache for public detector metadata. It is
not an order, fill, or signer store.

## Using the bot

Send `/start` to open the control panel. Key commands:

- `/scan` — run a fresh scan now and show the top opportunities. Results carry `🔄 Scan again · 🎛 Filters · 🏠 Menu` buttons; `🔄 Scan again` refreshes the same list in place (by current rating)
- `/filters` — open the filter panel (tap ➖/➕ to adjust each filter); one flat screen of steppers, with `🗓 Term` and `🏷 Category` opening a picker list
- `🔔 Alerts` (from the menu) — turn alerts on/off and set `⏱ Alert every` (how often the board refreshes)
- `/presets` — apply a built-in preset (`low-bankroll`, `balanced`, `high-pool`)
- `/pause` · `/resume` — turn auto-alerts off / on
- `/help` — command reference

### Duration (Term) filter

A single-select duration group based on each market's time-to-close:

| Term | Window |
|---|---|
| Closing soon | < 6h |
| Short | 6h – 3 days |
| Medium | 3 – 14 days |
| Long | 2 weeks – 2 months |
| Open-ended | > 2 months / no end date |

`Any` (default) spans all groups. Every opportunity card also shows its close timeframe (`⏳ 5h` / `⏳ 2d`, or `♾ no end date` when unknown).

## Run it yourself

See **`DEPLOY.md`** for the current Helsinki production path. Quick version:

```bash
git clone https://github.com/WinnGamer/polymarket-lp-radar.git
cd polymarket-lp-radar
cp .env.example .env   # paste your TELEGRAM_BOT_TOKEN
docker compose -f docker-compose.paid.yml up -d --build
```

## Disclaimer

The detector only finds opportunities. Actually farming LP rewards involves market-making risk (adverse selection) and is not guaranteed profit. Use at your own risk and check Polymarket availability in your jurisdiction.
