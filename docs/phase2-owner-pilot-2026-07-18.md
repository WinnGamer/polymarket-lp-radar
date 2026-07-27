# Phase 2 — owner pilot record (2026-07-18)

This is the operational record of the owner-only Phase 2 work completed on
2026-07-18. It contains no API keys, private keys, or Turnkey credentials.

## Decisions in force

- Production is on the Hetzner Helsinki server. The former DigitalOcean bot is
  disabled and retained only as rollback; do not run both at once.
- The Free detector remains read-only. Phase 2 remains owner-only; general-user
  auto-farming is disabled.
- The selected owner pilot signer is hosted in Turnkey. It is a custodial
  capability while active, so it is limited by explicit policies and small
  capital. Builder credentials and CLOB L2 credentials are not an order signer.
- The main Polymarket Safe and the isolated 26 pUSD Deposit Wallet are different
  accounts. Only the isolated wallet was used for the live quote test.
- A Deposit Wallet session signer is not order-only: it can sign arbitrary
  wallet batches while authorized. The public relayer rejected the required
  `authorizeSessionSigner` self-call, so this path is paused and must not be
  re-enabled without a documented supported Polymarket flow.

## Operational update (2026-07-25)

The owner-only main-account Safe path is now the active Phase 2 pilot path.
It uses the owner's EOA through Turnkey to sign bounded V2 CLOB limit orders
for the owner's Polymarket Safe; it is not a shared project wallet. The bot
starts only after an explicit Telegram confirmation of a scanner result,
maintains the required live connections/heartbeat, and fail-closes on a quote,
WebSocket, scoring, cancellation, or reconciliation error.

The controller reevaluates the selected market's rating and estimated payout.
It pauses after two consecutive below-floor checks. A PAUSED or ERROR terminal
message is authoritative; the status panel is refreshed after completion so it
does not continue to display an obsolete RUNNING state.

For calibration and a compact phone view, the owner panel provides `Farm
stats`. It reads and stores Polymarket's current reward-pool percentage plus
the confirmed UTC-day earnings for the active market. Observations are taken at
farm start, every five minutes, and after stop. They are informational only:
their failure cannot modify or stop trading.

## What was verified live

1. Helsinki passed Polymarket geolocation checks from Finland.
2. The isolated POLY_1271 Deposit Wallet was connected through Turnkey.
3. A two-sided, post-only 20-share quote was placed on the selected LP-reward
   market, held beyond the required order age, and both legs reported scoring.
4. The quote was cancelled and reconciled with no fill or residual position.
5. The test wallet's 26 pUSD was withdrawn through Polymarket Bridge to native
   Polygon USDC. The bridge recorded `COMPLETED`.

Relevant public transaction hashes:

- Deposit Wallet batch: `0x700c3912ede346dbda0ab82690d422e9edf7eac7e1b1c78e6b62422241f36d25`
- Bridge payout: `0xfc69b795bb1060927e6aec4313d8119295266118f67a0c5dd806f208e1a3936e`

The earlier relay attempt
`0x93297cfb362ff8327c4529cee3bead1352cbf95487e24141170ce3f1a90987eb`
failed internally before any pUSD transfer. It is recorded only for audit.

## Cancellation and manual-order safety

The automatic quoter stores every signed and acknowledged farm order ID in the
durable Phase 2 registry. Its normal stop/reprice/recovery path may cancel only
those known IDs, scoped to the active farm market. Unknown orders fail closed:
the bot stops and never cancels them.

No Phase 2 code may call `cancel_all()` as a fallback. The legacy owner-spike
cleanup previously had such a fallback; it was removed on 2026-07-18.

There is a separate Polymarket platform constraint: the REST order heartbeat is
account-wide. If it stops, Polymarket's dead-man switch can cancel **all** open
orders for that trading account, including manual orders that the bot did not
create. This is not a market-scoped cancellation endpoint and cannot be made
safe by filtering IDs in our code.

Therefore the current live owner pilot may start only when the authenticated
trading account has zero pre-existing orders, and manual orders must not be
added on that same account during the auto-farm session. For the future product,
the safe design is one dedicated farming wallet/account per user, separate from
the account where they place personal manual orders. Until that isolation exists,
the bot must display this restriction before starting a farm.

## Current bot behavior

1. The scanner shows owner-visible B+ opportunities with an estimated payout of
   at least $1/day and a reward minimum no greater than 20 shares.
2. The user chooses a market and confirms one fresh quote plan.
3. The process checks that there are no pre-existing open orders, starts the
   account heartbeat, posts two post-only legs, and evaluates scoring after the
   market's minimum order age.
4. It continues only while the rating and estimated profitability remain above
   the configured floor. Two consecutive below-floor checks stop the farm.
5. On stop/reprice/error it requests cancellation only for the recorded farm
   order IDs, then requires reconciliation snapshots before considering the
   session clean.
6. The `Farm stats` button shows current reward-pool share, its implied daily
   pace, and Polymarket's confirmed UTC-day earnings without background spam.

## Security follow-up

- Delete any temporary Turnkey policy created for one-time import, credential
  bootstrap, or the exact 26 pUSD withdrawal as soon as its operation is
  confirmed.
- Permanent Turnkey order policies must remain restricted to the intended
  exchange, wallet, chain, order type, and amount cap.
- Never put secrets in Git, Telegram messages, screenshots, logs, or project
  documentation.

## Operational update (2026-07-27): local owner signer

The owner explicitly replaced Turnkey signing with a local file-backed EOA
signer on Helsinki after Turnkey returned persistent HTTP 429 quota errors.
The key is stored only in a root-owned `0600` host file and mounted read-only
inside the bot container. It is not in Git, Telegram, SQLite, `.env`, or the
Docker environment. Before the switch, the bot verified that the local key
derives the configured owner EOA and completed an authenticated read-only CLOB
collateral preflight.

This is an explicit custodial choice for the owner-only pilot: a compromise of
host-root access can use the main Safe owner key. The order and cancellation
limits remain enforced by the bot, but they are not a replacement for custody
isolation. General-user auto-farming remains disabled.

## Confirmed-fill break-even exit

For owner farms, a confirmed bot-owned BUY fill triggers a separate post-only
SELL for exactly the filled token amount at the exact confirmed purchase price.
The bot never reprices this exit below break-even. It keeps that exit alive
with the account heartbeat for up to ten minutes by default; if it cannot
verify a fill or the time expires, it cancels the exit and reports the remaining
position rather than accepting an undisclosed loss.

## Next implementation gates

1. Add a dedicated farm wallet/account flow before allowing personal manual
   orders to coexist with auto-farming.
2. Add an explicit Telegram warning and preflight explaining the heartbeat
   constraint.
3. Verify main-account Safe onboarding independently, with a new temporary
   import policy, read-only preflight, and a tiny isolated live test.
4. Keep general-user auto-farming disabled until the signer, wallet isolation,
   cancellation, recovery, and incident-revocation paths are tested end to end.
