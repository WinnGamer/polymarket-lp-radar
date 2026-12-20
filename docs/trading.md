# Owner auto-farming

## From Scan to session

1. [The scan handler](../app/telegram/scanner.py) filters candidates. [Farm controls](../app/telegram/farming.py) fetch token routing, construct a two-sided plan and run paper preflight without signing.
2. The owner reviews the market, amount and floors. Confirmation passes the plan to [the controller](../phase2/trading/controller.py), which checks current profitability and permits one active child.
3. [The CLI](../phase2/owner_quoter.py) still defaults to paper mode. A live session uses a local file-backed signer and account credentials. [The session loop](../phase2/trading/session.py) bounds time and repricing cycles.
4. [The quote cycle](../phase2/trading/quoter.py) runs recovery, waits for both WebSockets and [REST heartbeat](../phase2/trading/heartbeat.py), then records the signed order IDs before [posting and validating](../phase2/trading/execution.py) the two legs.
5. The cycle monitors scoring, book changes, user events and stop requests. It attempts cancellation and [REST reconciliation](../phase2/recovery.py) before another cycle. Only a safe reprice result can continue a session.
6. [The exit manager](../phase2/trading/exit_manager.py) attempts post-only SELL orders at confirmed bot BUY prices when inventory checks pass. An order can remain unfilled. Check remaining quantity independently.

The controller monitors rating and estimated payout. Two consecutive unsuccessful checks request a stop. A quote session is finite even when profitability stays above the threshold.

See the [known limitations](risk-management.md) and [historical owner pilot](phase2-owner-pilot-2026-07-18.md).
