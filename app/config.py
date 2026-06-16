"""Configuration and default filter values."""
from __future__ import annotations

import os
from dataclasses import dataclass, asdict

# --- runtime config (from env) ---
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
DB_PATH = os.environ.get("DB_PATH", "lpradar.db")
SCAN_INTERVAL_SEC = int(os.environ.get("SCAN_INTERVAL_SEC", "180"))  # 3 min default
# Re-alert the same market only after the pool changes by this fraction, or after cooldown.
ALERT_COOLDOWN_SEC = int(os.environ.get("ALERT_COOLDOWN_SEC", "21600"))  # 6h
POOL_CHANGE_REALERT = float(os.environ.get("POOL_CHANGE_REALERT", "0.25"))  # 25%

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

# How many top markets to evaluate with the (expensive) orderbook competition pass.
MAX_BOOKS_PER_SCAN = int(os.environ.get("MAX_BOOKS_PER_SCAN", "40"))

# Earnings realism: the daily reward pool is split among ALL liquidity
# providers, never just you. Even when the orderbook snapshot shows ~0
# resting size in the zone (a thin/empty snapshot, not a real "you get it
# all"), assume you still share the pool with this many minimum-size makers,
# and never assume you capture more than MAX_CAPTURE of the pool.
ASSUMED_COMPETITORS = float(os.environ.get("ASSUMED_COMPETITORS", "3"))
MAX_CAPTURE = float(os.environ.get("MAX_CAPTURE", "0.5"))

# How many orderbook fetches may run concurrently. The competition pass is
# purely network-bound, so fetching books in parallel (bounded) makes /scan
# many times faster without hammering the API.
BOOK_CONCURRENCY = int(os.environ.get("BOOK_CONCURRENCY", "8"))


def _parse_ids(raw: str) -> frozenset[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError:
            pass
    return frozenset(ids)


# Access control: only these Telegram chat IDs may control the bot.
# Comma-separated, e.g. ADMIN_CHAT_IDS="123,456". Empty = allow everyone
# (handy for local testing). In production this is set to the owner's id so
# nobody else can change filters, run scans or receive alerts.
ADMIN_CHAT_IDS = _parse_ids(os.environ.get("ADMIN_CHAT_IDS", ""))


@dataclass
class Filters:
    """Per-user market filters. Mirrors Polymarket's Rewards UI columns."""
    min_lp_pool: float = 1.0       # Reward: min daily pool in USD
    max_spread: float = 5.0        # Max Spread: only markets requiring <= this many cents
    max_min_shares: float = 1000.0 # Min Shares: only markets whose min order size <= this
    min_price: float = 0.05        # Price: outcome midpoint lower bound
    max_price: float = 0.95        # Price: outcome midpoint upper bound
    max_competition: float = 0.0   # Comp.: max shares already resting in reward zone (0 = ignore)
    enabled: bool = True           # alerts on/off

    def to_dict(self) -> dict:
        return asdict(self)


DEFAULT_FILTERS = Filters()

# Built-in presets the user can apply.
PRESETS = {
    "low-bankroll": Filters(min_lp_pool=1, max_spread=5, max_min_shares=100,
                            min_price=0.05, max_price=0.20),
    "balanced": Filters(min_lp_pool=10, max_spread=4, max_min_shares=500,
                        min_price=0.10, max_price=0.90),
    "high-pool": Filters(min_lp_pool=200, max_spread=4, max_min_shares=2000,
                        min_price=0.10, max_price=0.90),
}
