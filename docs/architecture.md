# Runtime architecture

The project supports a single owner and one active farm. The default container runs the detector. The combined container adds a separate quoter subprocess. Reusing the existing CLI and SQLite files keeps upgrades compatible with the host layout.

| Responsibility | Code |
| --- | --- |
| Startup, Telegram registration and background jobs | [app/main.py](../app/main.py), [wiring](../app/telegram/wiring.py) |
| Telegram owner check | [access](../app/telegram/access.py) |
| Menu, filters, scans, alerts and farm actions | [Telegram handlers](../app/telegram/) |
| Public REST data and optional Redis | [Polymarket](../app/polymarket.py), [shared cache](../app/shared_cache.py) |
| Ratings, competition, filters and ranking | [scanner package](../app/scanner/) |
| Owner preferences, alert state, scan history | [detector database](../app/db.py) |
| Farm process, quote cycle, execution and exits | [trading package](../phase2/trading/) |
| WebSocket state, inventory and durable order ledger | [Phase 2 modules](../phase2/), [store](../phase2/store.py) |
| Sanitized diagnostics | [observability](../app/observability.py) |

## Boundaries

1. Commands and callback queries require both the private chat ID and the sender ID to equal `ADMIN_CHAT_ID`. A missing or nonpositive ID prevents startup. Only this ID is queried for background alert delivery. Existing user rows can stay in SQLite without granting access.
2. The board and profitability monitor share ranked public data. A scan alone cannot sign or submit an order. Trading clients load lazily in the combined image.
3. The owner confirms a selected plan. The controller starts a subprocess and consumes its result. Only the worker manages orders. Telegram notifications read the ledger.
4. Historical signer helpers remain available to regression tests but are excluded from Docker builds. The retired onboarding runtime, invite redemption and mass broadcast routes are removed.

## Offline validation

Use Python 3.12 and install both requirements files plus pytest and pytest-asyncio. Run `python -m pytest -q`. No owner credentials are needed. The backup test also needs Bash and the Linux file permission model.

See [scanner](scanner.md), [trading](trading.md), [risk management](risk-management.md) and [deployment](deployment.md).
