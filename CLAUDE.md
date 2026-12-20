# LP Radar maintenance

This is a private Telegram detector and a working single-owner auto-farmer. Read the [architecture](docs/architecture.md), [trading lifecycle](docs/trading.md) and [risk controls](docs/risk-management.md) first. Historical design notes are in [the archive](docs/archive/README.md).

- The owner must use a private chat matching `ADMIN_CHAT_ID`. Never grant access based on saved invite codes.
- Keep the detector image independent of trading dependencies. The production signer is file-backed. L2 credentials alone cannot sign new orders.
- Preserve the durable order registry and reconciliation before resuming quoting. Use simulated gateways for development and tests.
- Run `python -m pytest -q` with both dependency sets installed. The [deployment guide](docs/deployment.md) describes the automatic deployment on pushes to main.
