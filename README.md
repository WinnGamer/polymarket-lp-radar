# polymarket-lp-radar

Private Telegram workspace for one owner. Scan Polymarket LP rewards, receive alerts and optionally run a confirmed two-sided auto-farm on one market. The detector works without wallet keys. The trading image uses a separate owner signer and a durable order ledger.

## What it does

1. **Full sweep** — paginates the CLOB `GET /sampling-markets` feed (the canonical LP-reward list), keeping markets with an active reward pool (`rewards.rates[].rewards_daily_rate > 0`).
2. **User filters** — mirror Polymarket's Rewards columns. The **Filters** screen is a single flat list of steppers (min daily pool, **min payout** $/day, **max competition** ceiling, max spread, max min-shares, price band, **min rating**, result count **Top N**); **duration (Term)** and **category** open a picker list, and **min time-to-close** sits on the Term screen. Notifications (on/off + **⏱ refresh cadence**) live in their own **🔔 Alerts** screen.
3. **Competition pass** — for markets passing coarse filters, pulls the orderbook (one batched `POST /books` call) and sums the resting size inside the reward zone (within `max_spread` of the **live midpoint**). Shown per card as a crowdedness label — `None / Low / Mild / Medium / High / Intense` (`n/a` when the book wasn't measured) — plus the **live top-of-book spread** (`↔ book N¢`, or `bid-only` / `ask-only` on a one-sided book).
4. **Opportunity score** — a 0–100 rating blending capital efficiency, pool size (the prize), your share vs competition, spread room, entry cost, and a direct priority for a lower **min-shares** requirement — multiplied by trap guards: markets closing soon are penalised, a **$1/day payout floor** (Polymarket pays nothing below it) crushes markets whose realistic cut nets under $1/day, ≈50/50 prices are favoured over extremes, and effectively-resolved / dislocated / barely-traded books are sunk. Tiers: S 🔥 / A 🟢 / B 🔵 / C 🟡 / D ⚪.
5. **Alerts** — a **single self-updating board** for the owner, deduped per event. Routine refreshes edit the same message in place (no flood, the control panel stays put); a genuinely new/changed market re-posts it so it pings. Set cadence via the **⏱ Alert every** filter (5m–6h, default 30m).

## Status

**Owner-only.** The combined deployment runs on Helsinki. Phase 2 has an owner-only,
file-backed local Safe signer and finite two-sided quote mechanics. The owner can
confirm a matching market from Scan and the bot farms it only while the
profitability floor remains met; it stops fail-closed and reconciles its own
recorded order IDs. A confirmed bot-owned fill receives a post-only break-even
SELL at the exact fill price; it is never automatically repriced below that
price. Only the configured Telegram owner can use the bot, including scans and alerts.

The detector is protected against unnecessary public API traffic: market and
reward data use TTL caches (Redis is optional), orderbooks are batched, and a
shared REST token bucket respects Polymarket `429 Retry-After` responses.
The profitability monitor reads scanner ratings. The worker checks orders, fills and inventory through live streams and authenticated reconciliation.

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

In the owner’s private chat, send `/start` to open the control panel. Key commands:

- `/scan` — run a fresh scan now and show the top opportunities. Results carry `🔄 Scan again · 🎛 Filters · 🏠 Menu` buttons; `🔄 Scan again` refreshes the same list in place (by current rating)
- `/filters` — open the filter panel (tap ➖/➕ to adjust each filter); one flat screen of steppers, with `🗓 Term` and `🏷 Category` opening a picker list
- `🔔 Alerts` (from the menu) — turn alerts on/off and set `⏱ Alert every` (how often the board refreshes)
- `/presets` — apply a built-in preset (`low-bankroll`, `balanced`, `high-pool`)
- `/pause` · `/resume` — turn auto-alerts off / on
- `/paid` — open Auto-farm when enabled. Starting requires explicit confirmation.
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

For a detector-only installation, copy `.env.example` to `.env`, set `TELEGRAM_BOT_TOKEN` and your positive numeric `ADMIN_CHAT_ID`, then run `docker compose up -d --build`. Use a separate token for development. Never run two polling processes on the same token.

The combined owner deployment requires host-mounted configuration, credentials and a read-only signer. Follow the [deployment guide](docs/deployment.md) before starting it.

## Maintenance

- [Architecture and module map](docs/architecture.md)
- [Scanner and ranking](docs/scanner.md)
- [Trading lifecycle](docs/trading.md) and [risk controls](docs/risk-management.md)
- [Operations and logs](docs/deployment.md#operational-logs)
- [Roadmap](docs/roadmap.md) and [historical documents](docs/archive/README.md)

## Disclaimer

The detector only finds opportunities. Actually farming LP rewards involves market-making risk (adverse selection) and is not guaranteed profit. Use at your own risk and check Polymarket availability in your jurisdiction.
