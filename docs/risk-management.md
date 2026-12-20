# Risk controls and known limitations

The bot is private. Never share credentials in Telegram. The local signer is available to the server administrator. Do not mix manual and bot orders on the same account during a session. An account-wide heartbeat expiry can affect orders outside the bot's registry.

The [limits module](../phase2/limits.py) reads server caps. Telegram filters can narrow selection. The worker checks account order state, stream readiness and persisted order ownership. See [trading](trading.md) for the sequence.

## Open issues retained during the structural refactor

| Case | What to check |
| --- | --- |
| A partially filled SELL disappears from open orders | The exit monitor checks order IDs and can overstate completion. Verify cumulative sold quantity and remaining inventory. |
| Stop during an exit | The controller's default 75-second cleanup timeout is shorter than the default 600-second exit wait. Verify open orders and positions after stopping. |
| A board refresh replaces a ranked selection | Read the market name and size on the confirmation screen. Refresh before choosing again. |
| An old confirmation is still visible | There is no explicit time limit. Use a new scan and review the plan again. |
| UI rating floor below 52 | The profitability monitor still enforces a base rating of 52. |

If state is unclear, stop new sessions, review the durable ledger alongside exchange orders, trades and positions, and resolve outstanding orders before restarting. Logs are diagnostic evidence only. A posted exit price does not guarantee a completed sale.
