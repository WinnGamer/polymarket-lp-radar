# Deploy — LP Radar (Helsinki production)

Production runs as one combined detector + owner Phase 2 control process on the
Hetzner Helsinki server (`89.167.72.44`). The old DigitalOcean container is an
offline rollback copy with `restart=no`; never run both with the same Telegram
token. Live paths: repo `/opt/lp-radar-paid`, secrets `/etc/lp-radar-paid`, Phase
2 DB `/var/lib/lp-radar-paid/phase2.db`.

## Installation profiles

Use the default Compose file and `.env` for the owner-only detector. It needs `TELEGRAM_BOT_TOKEN` and a positive numeric `ADMIN_CHAT_ID` for the owner's private Telegram chat. Keep `PHASE2_BOT_ENABLED` off. This image contains no trading package.

For the combined deployment, use Docker Compose on the configured Linux host and the checkout at `/opt/lp-radar-paid`. Keep configuration files under `/etc/lp-radar-paid` with restricted access (root:lpradar, mode 0640). The paid Compose file loads all five files in order.

- `bot.env` supplies the Telegram token, owner ID and scanner settings.
- `phase2-main-safe.env` supplies the Safe wallet configuration and owner signer file path.
- `phase2-main-clob.env` supplies the owner's CLOB credentials.
- `phase2-builder.env` supplies builder settings.
- `phase2-session.env` remains a required Compose input for compatibility. No hosted signer onboarding runs.

See [the template](../.env.phase2.example) for names only. Check the [file-backed signer](#active-owner-only-local-signer) and the configured capital caps before enabling trading. Keep the existing databases and volumes. Previously issued invites no longer grant access. No user rows or prior orders are deleted on upgrade.

## Run 24/7

Before restarting or merging a release, stop the farm, verify open orders and inventory independently and check both backups. Do not rely on a process restart to close positions.


```bash
docker compose -f docker-compose.paid.yml up -d --build
```

The production Compose file also starts an internal Redis container with a
named volume. It has no public port and is only an optional cache for public
detector metadata. If it is temporarily unavailable, LP Radar continues with
fresh API reads; the execution worker verifies its own live market state.

Public detector REST traffic is additionally protected by a shared token bucket
(`API_MAX_REQUESTS_PER_SEC=6`, `API_BURST_REQUESTS=12` by default). It honors
Polymarket `429 Retry-After` responses. Keep the defaults unless an operational
review shows a justified change; this limiter does not replace the active farm
WebSocket path.

The container has `restart: always`, so it survives reboots and process crashes.
It also exposes a Docker **healthcheck**: a background job rewrites
`/data/heartbeat` every minute, and the healthcheck flags the container
unhealthy (visible in `docker ps`) if that file goes stale. Docker does **not**
restart an unhealthy container by itself; the external watchdog below closes
that gap.

### Down-alerts to the admin (two layers)

So a crash/hang isn't only visible in `docker ps`, the admin gets pinged:

1. **Startup ping (in-app).** On boot the bot sends `🟢 LP Radar online` to
   `ADMIN_CHAT_ID`. An unexpected online ping means the process restarted.
   Zero setup — just needs `ADMIN_CHAT_ID` in `bot.env`.

2. **External watchdog (`scripts/watchdog.sh`).** Covers the case the bot can't
   report itself (fully down/hung). A cron job outside the container reads the
   Docker health status, restarts missing/stopped/unhealthy services, throttles
   retries to once per 10 minutes, and Telegram-pings the admin on transitions.
   It discovers the Compose container dynamically and does not depend on a
   Docker named-volume path. Install the versioned cron and logrotate configs
   once on the droplet:

   ```bash
   chmod +x /opt/lp-radar-paid/scripts/watchdog.sh
   sudo install -m 0644 /opt/lp-radar-paid/ops/lp-radar-watchdog.cron /etc/cron.d/lp-radar-watchdog
   sudo install -m 0644 /opt/lp-radar-paid/ops/lp-radar-watchdog.logrotate /etc/logrotate.d/lp-radar-watchdog
   ```

   Safe check: run `WATCHDOG_DRY_RUN=1 scripts/watchdog.sh`. A destructive
   recovery drill (`docker compose stop`) should only be done during a planned
   maintenance window; within two minutes the watchdog should start it again.

## 5b. Automatic deploys (CI/CD)

Pushes to `main` (and every PR into it) run the `test` job first — installs
both requirements files, pytest and pytest-asyncio and runs the full suite. Only once tests pass does
the `deploy` job SSH into Helsinki, run `git pull` + `docker compose -f
docker-compose.paid.yml up -d --build`, and prune old images. It does **not**
run `compose down` first, so a
broken build leaves the running bot untouched instead of taking it offline. A
red test run now blocks the deploy entirely instead of shipping straight to
production.

The deploy step also polls `docker inspect`'s health status for up to 5
minutes after `up -d --build`, so a build that succeeds but crashes/hangs on
boot fails the workflow run instead of going green blind.

The workflow has `script_stop: true`, so if any step fails (e.g. the droplet's
`git pull` loses auth), the run goes **red** instead of silently "succeeding"
while shipping nothing.

## 5c. SQLite backups

`scripts/backup_sqlite.sh` discovers the live `/data` Docker mount and uses
Python's SQLite backup API to take a consistent snapshot while the bot keeps
running. Every backup is integrity-checked, gzip-compressed, written with mode
`0600`, and accompanied by a SHA-256 checksum. Local retention defaults to 14
days.

Install the daily 03:15 UTC cron and log rotation once on Helsinki. The cron
backs up both the detector and Phase 2 databases into separate folders. Treat both backups as sensitive. The signer file is outside the database backups.

```bash
chmod +x /opt/lp-radar-paid/scripts/backup_sqlite.sh
sudo install -m 0644 /opt/lp-radar-paid/ops/lp-radar-backup.cron /etc/cron.d/lp-radar-backup
sudo install -m 0644 /opt/lp-radar-paid/ops/lp-radar-backup.logrotate /etc/logrotate.d/lp-radar-backup
```

Run and verify a backup manually:

```bash
/opt/lp-radar-paid/scripts/backup_sqlite.sh
cd /var/backups/lp-radar
sha256sum -c "$(ls -1t lpradar-*.sha256 | head -n1)"
```

The local backup directory is deliberately outside the Compose volume, so it
protects against volume corruption or accidental volume removal. It is still on
the same droplet and therefore is **not an off-site disaster-recovery copy**.
Because the DB contains Telegram IDs and invite state, copy these archives only
to encrypted private storage (for example an `rclone crypt` remote backed by a
DigitalOcean Space). Keep those credentials outside the repository.

**There are two separate auth legs — both must be set up, or deploys silently no-op.**

**Leg 1 — GitHub Actions → droplet (run the deploy over SSH).** Add these repo
secrets (Settings → Secrets and variables → Actions):

| Secret | Value |
|---|---|
| `HETZNER_HOST` | `89.167.72.44` |
| `HETZNER_USER` | `lpradar` |
| `HETZNER_SSH_KEY` | private key whose public half is authorized for `lpradar` |
| `TELEGRAM_BOT_TOKEN` | kept for reference; the live token lives in the server's `bot.env` |

**Leg 2 — droplet → GitHub (so `git pull` works on a private repo).** Without
this, the deploy's `git pull` fails and the server stays on an old commit.
On the droplet:

```bash
# 1. Generate a key dedicated to repo read access
ssh-keygen -t ed25519 -f ~/.ssh/gh_repo -N "" -C "lp-radar-server"
cat ~/.ssh/gh_repo.pub        # add this under repo Settings → Deploy keys (read-only is enough)

# 2. Tell git to use it for github.com
cat >> ~/.ssh/config <<'EOF'
Host github.com
  IdentityFile ~/.ssh/gh_repo
  IdentitiesOnly yes
EOF
chmod 600 ~/.ssh/config

# 3. Switch the repo's remote to SSH and verify
cd /opt/lp-radar-paid
git remote set-url origin git@github.com:WinnGamer/polymarket-lp-radar.git
ssh -T git@github.com         # should greet you, then:
git pull origin main
```

The deploy never overwrites the server's `bot.env`, so all runtime config
(`TELEGRAM_BOT_TOKEN`, `ADMIN_CHAT_ID`, scan tuning, …) is managed on the server.

## 6. Use it

Open Telegram, find your bot, send `/start` to get the control panel. Then e.g. `/presets` → pick `low-bankroll`, `/scan`, and turn alerts on (🔔). Alerts are a **single self-updating board**: routine refreshes edit the same message in place (no spam), and a genuinely new market re-posts it so it pings (tap **🗑 Delete** under a board to dismiss it — a fresh one posts next time something matches). Scan results carry `🔄 Scan again / 🎛 Filters / 🏠 Menu` buttons (Scan again refreshes the list in place). Use `/filters` to fine-tune — one flat screen of steppers (pool, payout, price band, max-spread, min-shares, **min rating**, **🔢 Top: N** result count), plus **Term** duration and category pickers (min-close lives on the Term screen). Alert on/off and the **⏱ Alert every** cadence live in the **🔔 Alerts** section of the menu; `/pause` · `/resume` also toggle alerts.

## Operations

```bash
docker compose -f docker-compose.paid.yml logs -f
docker compose -f docker-compose.paid.yml restart
git pull && docker compose -f docker-compose.paid.yml up -d --build
```

Detector state persists in `lpradar-paid-bot-data`; Phase 2 state is bind-mounted
from `/var/lib/lp-radar-paid`. `/paid` is owner-only. It never starts a trade
without Telegram confirmation of a scanner result.

## Active owner-only local signer

The active production signer is a local EOA key for the owner's one-of-one
Polymarket Safe. This is an explicit custodial owner-pilot decision: host-root
access can use the key. It is **not** a general-user onboarding design.

Keep the key only in `/etc/lp-radar-paid/secrets/owner-eoa.key`, owned by root
with mode `0600`. It is mounted read-only into the bot as
`/run/secrets/owner-eoa.key`. It must never be committed, added to `.env`, sent
through Telegram, or printed to a terminal/log.

The server environment must use:

```bash
PHASE2_OWNER_PRIVATE_KEY_FILE=/run/secrets/owner-eoa.key
PHASE2_OWNER_EOA=<owner EOA address>
```

The process rejects a non-`0600` file and verifies that the key derives exactly
`PHASE2_OWNER_EOA` before it creates a CLOB client. After any signer change, run
the read-only CLOB preflight before starting a farm. Legacy hosted-signing and
session-import flows are retired and unavailable in production.


## Operational logs

Both Docker images set `LP_LOG_DIR=/data/logs` on their persistent volume. Local runs default to `logs/`. The bot writes four files. The live worker opens the fifth on startup. Paper preflight keeps its original stdout protocol.

| File | Events |
| --- | --- |
| `scanner.log` | Manual scans, board refreshes and SQLite snapshot counts |
| `trading.log` | Starts, profitability stops, manual stops and process outcomes |
| `errors.log` | Bot warnings and errors, including failed child exits |
| `fills.log` | Confirmed ledger fills observed by the bot, with side, size and price |
| `recovery.log` | Worker reconciliation attempts, cancellation counts, safe or blocked outcomes |

Each file rotates at 5 MiB and retains three previous files. Check the free space on the volume. Timestamps are UTC. Application diagnostics use fixed event names and approved numeric fields or action codes. Arbitrary SDK messages, exception bodies and Telegram updates are omitted. Inspect the ledger and exchange for authoritative execution state. An abrupt shutdown can lose queued diagnostics.

If the log directory is unavailable, the bot reports the problem on stderr and continues with sanitized console diagnostics. Check volume ownership and free space. Logging never authorizes or retries an order.
