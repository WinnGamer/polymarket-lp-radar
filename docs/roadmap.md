# Owner roadmap

Implemented capabilities include filtered discovery, a private alert board, owner-confirmed automatic LP farming, two-sided post-only quoting, reconciliation, reward observations and operational logs.

## Candidate work for separate review

1. Reconcile confirmed exit quantities and coordinate shutdown during a pending exit.
2. Bind market selections to immutable snapshots and expire old confirmations.
3. Decide how to display and enforce the minimum rating across UI and execution.
4. Add end-to-end failure simulations and evaluate session-level PnL using historical observations.

These are proposals. No automatic changes to pricing, capital limits or rating weights are enabled. The owner-only model does not require subscriptions or external wallet onboarding.

See [known limitations](risk-management.md) and the [archive](archive/README.md).
