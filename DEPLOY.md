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

The container has `restart: always`, so it survives reboots and crashes. It also
exposes a Docker **healthcheck**: a background job rewrites `/data/heartbeat`
every minute, and the healthcheck flags the container unhealthy (visible in
`docker ps`) if that file goes stale — catching a hung event loop that
`restart: always` alone would miss.

## 5b. Automatic deploys (CI/CD)

Pushes to `main` deploy automatically via GitHub Actions
(`.github/workflows/deploy.yml`): the workflow SSHes into the droplet, runs
`git pull` + `docker compose up -d --build`, and prunes old images. It does
**not** run `compose down` first, so a broken build leaves the running bot
untouched instead of taking it offline.

One-time setup — add these repo secrets (Settings → Secrets and variables →
Actions):

| Secret | Value |
|---|---|
| `DO_HOST` | droplet public IPv4 |
| `DO_USER` | `root` (or your deploy user) |
| `DO_SSH_KEY` | a private key whose public half is in the droplet's `~/.ssh/authorized_keys` |
| `TELEGRAM_BOT_TOKEN` | kept for reference; the live token lives in the droplet's `.env` |

The deploy never overwrites the droplet's `.env`, so all runtime config
(`TELEGRAM_BOT_TOKEN`, `ADMIN_CHAT_ID`, scan tuning, …) is managed on the server.

## 6. Use it

Open Telegram, find your bot, send `/start` to get the control panel. Then e.g. `/presets` → pick `low-bankroll`, `/scan`, and turn alerts on (🔔). Alerts are a **single self-updating board**: routine refreshes edit the same message in place (no spam), and a genuinely new market re-posts it so it pings (tap **🗑 Delete** under a board to dismiss it — a fresh one posts next time something matches). Scan results carry `🔄 Scan again / 🎛 Filters / 🏠 Menu` buttons (Scan again refreshes the list in place). Use `/filters` to fine-tune (pool, price band, **min rating**, **Term** duration, category, **🔢 Top: N** result count; max-spread / min-shares / min-close are under **⚙️ Advanced**). Alert on/off and the **⏱ Alert every** cadence live in the **🔔 Alerts** section of the menu; `/pause` · `/resume` also toggle alerts.

## Operations

```bash
docker compose logs -f         # tail logs
docker compose restart         # restart
docker compose pull && docker compose up -d --build   # update after git pull
git pull && docker compose up -d --build              # deploy new code
```

Data (SQLite with users/filters/alert state) persists in the `lpradar-data` Docker volume.
