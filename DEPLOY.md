# Deploy — LP Radar (24/7 detector)

The detector is a single long-running process. It runs anywhere with Docker. Below is the DigitalOcean path.

## 0. Prerequisites

- A Telegram bot token from [@BotFather](https://t.me/BotFather).
- A DigitalOcean account (already connected).

## 1. Create a Droplet

- Smallest size is enough: **Basic / Regular, 1 vCPU / 1 GB RAM** (~$6/mo).
- Image: **Ubuntu 24.04 LTS**.
- Add your SSH key.

## 2. Install Docker on the Droplet

```bash
ssh root@<droplet-ip>
curl -fsSL https://get.docker.com | sh
```

## 3. Get the code

```bash
git clone https://github.com/WinnGamer/polymarket-lp-radar.git
cd polymarket-lp-radar
```

## 4. Configure

```bash
cp .env.example .env
nano .env   # paste your TELEGRAM_BOT_TOKEN
```

## 5. Run 24/7

```bash
docker compose up -d --build
```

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
   Zero setup — just needs `ADMIN_CHAT_ID` in `.env`.

2. **External watchdog (`scripts/watchdog.sh`).** Covers the case the bot can't
   report itself (fully down/hung). A cron job outside the container reads the
   Docker health status, restarts missing/stopped/unhealthy services, throttles
   retries to once per 10 minutes, and Telegram-pings the admin on transitions.
   It discovers the Compose container dynamically and does not depend on a
   Docker named-volume path. Install the versioned cron and logrotate configs
   once on the droplet:

   ```bash
   chmod +x /opt/lp-radar/scripts/watchdog.sh
   install -m 0644 /opt/lp-radar/ops/lp-radar-watchdog.cron /etc/cron.d/lp-radar-watchdog
   install -m 0644 /opt/lp-radar/ops/lp-radar-watchdog.logrotate /etc/logrotate.d/lp-radar-watchdog
   ```

   Safe check: run `WATCHDOG_DRY_RUN=1 scripts/watchdog.sh`. A destructive
   recovery drill (`docker compose stop`) should only be done during a planned
   maintenance window; within two minutes the watchdog should start it again.

## 5b. Automatic deploys (CI/CD)

Pushes to `main` (and every PR into it) run the `test` job first — installs
`requirements.txt` + pytest and runs the full suite. Only once tests pass does
the `deploy` job SSH into the droplet, run `git pull` + `docker compose up -d
--build`, and prune old images. It does **not** run `compose down` first, so a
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

Install the daily 03:15 UTC cron and log rotation once on the droplet:

```bash
chmod +x /opt/lp-radar/scripts/backup_sqlite.sh
install -m 0644 /opt/lp-radar/ops/lp-radar-backup.cron /etc/cron.d/lp-radar-backup
install -m 0644 /opt/lp-radar/ops/lp-radar-backup.logrotate /etc/logrotate.d/lp-radar-backup
```

Run and verify a backup manually:

```bash
/opt/lp-radar/scripts/backup_sqlite.sh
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
| `DO_HOST` | droplet public IPv4 |
| `DO_USER` | `root` (or your deploy user) |
| `DO_SSH_KEY` | a private key whose public half is in the droplet's `~/.ssh/authorized_keys` |
| `TELEGRAM_BOT_TOKEN` | kept for reference; the live token lives in the droplet's `.env` |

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
cd /opt/lp-radar
git remote set-url origin git@github.com:WinnGamer/polymarket-lp-radar.git
ssh -T git@github.com         # should greet you, then:
git pull origin main
```

The deploy never overwrites the droplet's `.env`, so all runtime config
(`TELEGRAM_BOT_TOKEN`, `ADMIN_CHAT_ID`, scan tuning, …) is managed on the server.

## 6. Use it

Open Telegram, find your bot, send `/start` to get the control panel. Then e.g. `/presets` → pick `low-bankroll`, `/scan`, and turn alerts on (🔔). Alerts are a **single self-updating board**: routine refreshes edit the same message in place (no spam), and a genuinely new market re-posts it so it pings (tap **🗑 Delete** under a board to dismiss it — a fresh one posts next time something matches). Scan results carry `🔄 Scan again / 🎛 Filters / 🏠 Menu` buttons (Scan again refreshes the list in place). Use `/filters` to fine-tune — one flat screen of steppers (pool, payout, price band, max-spread, min-shares, **min rating**, **🔢 Top: N** result count), plus **Term** duration and category pickers (min-close lives on the Term screen). Alert on/off and the **⏱ Alert every** cadence live in the **🔔 Alerts** section of the menu; `/pause` · `/resume` also toggle alerts.

## Operations

```bash
docker compose logs -f         # tail logs
docker compose restart         # restart
docker compose pull && docker compose up -d --build   # update after git pull
git pull && docker compose up -d --build              # deploy new code
```

Data (SQLite with users/filters/alert state) persists in the `lpradar-data` Docker volume.
