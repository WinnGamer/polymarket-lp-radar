"""Configuration and default filter values."""
from __future__ import annotations

import os
from dataclasses import dataclass, asdict

# --- runtime config (from env) ---
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
DB_PATH = os.environ.get("DB_PATH", "lpradar.db")
# WAL lets a reader and a writer touch the DB at once instead of a single
# file-level lock (SQLite's default DELETE journal mode) — the bot has many
# concurrent handlers (alert_job, scan, admin commands) each opening their own
# short-lived connection, so this avoids "database is locked" under load.
# busy_timeout makes a connection that DOES hit a lock retry for this many ms
# before raising, instead of failing immediately.
DB_BUSY_TIMEOUT_MS = int(os.environ.get("DB_BUSY_TIMEOUT_MS", "5000"))
ADMIN_CHAT_ID: int = int(os.environ.get("ADMIN_CHAT_ID", "0"))
MAX_USERS: int = int(os.environ.get("MAX_USERS", "50"))
# Owner-only Phase 2 control panel. The default is deliberately off so the
# read-only detector image never imports or loads signing dependencies/secrets.
PHASE2_BOT_ENABLED = os.environ.get("PHASE2_BOT_ENABLED", "").lower() in {
    "1", "true", "yes",
}
SCAN_INTERVAL_SEC = int(os.environ.get("SCAN_INTERVAL_SEC", "180"))  # alert-job cadence
# Detector cache policy.  Market metadata changes relatively slowly, while the
# price/competition derived from an orderbook must be much fresher.  These are
# deliberately detector-only values: an active Phase 2 farm must use its live
# WebSocket/authoritative REST checks, never this cache.
MARKET_CACHE_TTL_SEC = int(os.environ.get("MARKET_CACHE_TTL_SEC", "120"))
BOOK_CACHE_TTL_SEC = int(os.environ.get("BOOK_CACHE_TTL_SEC", "30"))
# Optional shared cache for the public detector.  Empty means in-process-only.
# A Redis outage is non-fatal: callers fall back to fresh public API requests.
CACHE_REDIS_URL = os.environ.get("CACHE_REDIS_URL", "")
CACHE_REDIS_PREFIX = os.environ.get("CACHE_REDIS_PREFIX", "lpradar:detector:v1")
API_MAX_REQUESTS_PER_SEC = float(os.environ.get("API_MAX_REQUESTS_PER_SEC", "6"))
API_BURST_REQUESTS = int(os.environ.get("API_BURST_REQUESTS", "12"))
# How often the alert job wakes up. It ticks frequently but only acts for a
# user once their own ``alert_interval_sec`` has elapsed (per-user digest
# cadence), so a short tick just gives the per-user intervals fine granularity
# without re-sweeping markets (the heavy market/book fetches stay cached).
ALERT_JOB_TICK_SEC = int(os.environ.get("ALERT_JOB_TICK_SEC", "60"))
# A manual /scan ("Scan again") accepts a book snapshot this old.  It does not
# force a full market-metadata sweep: that has its own 1-3 minute TTL above.
# Keeps rapid re-scans cheap while a user still receives a near-live book.
SCAN_FRESH_MIN_AGE_SEC = int(os.environ.get("SCAN_FRESH_MIN_AGE_SEC", "20"))
# Re-alert the same market only after the pool changes by this fraction, or after cooldown.
ALERT_COOLDOWN_SEC = int(os.environ.get("ALERT_COOLDOWN_SEC", "21600"))  # 6h
POOL_CHANGE_REALERT = float(os.environ.get("POOL_CHANGE_REALERT", "0.25"))  # 25%

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

# Liveness heartbeat: a background job rewrites this file every
# HEARTBEAT_INTERVAL_SEC seconds; the Docker healthcheck reads its freshness to
# detect a hung (not merely crashed) process. Empty = disabled (the default for
# local/dev and tests); the container sets it to /data/heartbeat.
HEARTBEAT_FILE = os.environ.get("HEARTBEAT_FILE", "")
HEARTBEAT_INTERVAL_SEC = int(os.environ.get("HEARTBEAT_INTERVAL_SEC", "60"))

# How many top markets to evaluate with the (expensive) orderbook competition pass.
MAX_BOOKS_PER_SCAN = int(os.environ.get("MAX_BOOKS_PER_SCAN", "40"))

# Earnings realism: the daily reward pool is split among ALL liquidity
# providers, never just you. Even when the orderbook snapshot shows ~0
# resting size in the zone (a thin/empty snapshot, not a real "you get it
# all"), assume you still share the pool with this many minimum-size makers,
# and never assume you capture more than MAX_CAPTURE of the pool.
ASSUMED_COMPETITORS = float(os.environ.get("ASSUMED_COMPETITORS", "3"))
# Unknown competition (book not fetched — the "n/a" cards) is treated more
# cautiously than a *confirmed* empty book: not having looked isn't evidence of
# low competition, so assume a higher baseline. Guess pending scan_log tuning.
ASSUMED_COMPETITORS_UNKNOWN = float(os.environ.get("ASSUMED_COMPETITORS_UNKNOWN", "6"))
# A *measured* empty book (competition == 0 — the "None" cards) is a mixed
# signal: genuinely low competition (a plus), but an empty/wide book is also
# suspicious — the market may be near-dead, or competitors can flood in the
# moment a reward shows up. So we don't credit you the whole pool: assume more
# hidden/incoming competition than a healthy "Low" book (3), but less than a
# book we never looked at (6, since here we DID look and saw nothing). This is
# what ranks the levels Low > None > Mild: None keeps its low-competition
# credit (beats Mild/Medium/High) but sits just behind a confirmed-live Low.
ASSUMED_COMPETITORS_ZERO = float(os.environ.get("ASSUMED_COMPETITORS_ZERO", "5"))
MAX_CAPTURE = float(os.environ.get("MAX_CAPTURE", "0.5"))
# Flat confidence haircut applied to the rating when competition is unknown
# (the "n/a" cards — book not fetched). "Not measured" is weaker evidence than
# a confirmed-empty book, so an unmeasured market should rank clearly below an
# otherwise-identical measured one — not just a token nudge. This is on top of
# the higher ASSUMED_COMPETITORS_UNKNOWN baseline (which dampens the share side);
# together they push n/a markets down a tier. Guess pending scan_log tuning.
RATING_UNKNOWN_PENALTY = float(os.environ.get("RATING_UNKNOWN_PENALTY", "0.80"))

# --- $1/day minimum payout (verified from the docs) ---
# Polymarket pays LP rewards once a day, but pays NOTHING on a market where your
# daily earnings fall below this floor. A market whose realistic est_daily is
# under MIN_PAYOUT_PER_DAY is worthless to an LP no matter how fat the headline
# pool looks (a huge pool split among thousands of competitors can leave you
# under $1 → $0 paid). The rating gates the whole score on this: zero credit at
# or below the floor, ramping to full credit by PAYOUT_FULL_MULT × the floor, so
# "how much you can actually earn" becomes the dominant priority near the bottom.
MIN_PAYOUT_PER_DAY = float(os.environ.get("MIN_PAYOUT_PER_DAY", "1.0"))
PAYOUT_FULL_MULT = float(os.environ.get("PAYOUT_FULL_MULT", "3.0"))

# --- price centrality: prefer ≈50/50 markets over extreme-priced ones ---
# A coin-flip market (outcome price near 0.50) is a better LP play than a cheap
# longshot (<0.10) or a near-certainty (>0.90): two-sided quoting is symmetric,
# inventory risk is balanced, and the price sits far from the 0/1 boundary where
# a resolution gap wipes a resting position. At the extremes two-sided quoting is
# also MANDATORY just to score, and there's little room between quote and bound.
# So compute_rating multiplies the score by a 0..1 factor (scanner.price_quality)
# that is 1.0 at 0.50 and falls toward the edges. PRICE_EXTREME_PENALTY is the
# haircut at the very edge (price 0 or 1); PRICE_EXTREME_POW shapes the curve
# (>1 keeps the centre near-flat and concentrates the penalty at the extremes).
# Penalty 0 disables the factor entirely. Guesses pending scan_log tuning.
PRICE_EXTREME_PENALTY = float(os.environ.get("PRICE_EXTREME_PENALTY", "0.35"))
PRICE_EXTREME_POW = float(os.environ.get("PRICE_EXTREME_POW", "2.0"))

# --- dislocated-book guard: sink markets whose live spread is grossly wide ---
# A healthy LP market has a tight top-of-book spread (a few cents, near the
# reward zone). A book whose two sides sit tens of cents apart is DISLOCATED —
# most often an effectively-resolved outcome still left open (the losing side's
# bids collapse toward 0 while stale asks remain), or a market too illiquid to
# quote safely. In both cases the "midpoint" is meaningless and resolution-gap /
# adverse-selection risk is severe. So compute_rating multiplies the score by a
# 0..1 factor (scanner.book_spread_quality): full credit while the measured
# live spread ≤ BOOK_SPREAD_OK_CENTS, ramping down to BOOK_SPREAD_MAX_PENALTY by
# BOOK_SPREAD_BAD_CENTS. Only applies to a MEASURED two-sided book — a one-sided
# or unfetched book (book_spread None) is left untouched (see book_state). The
# card also flags ⚠️ once the spread crosses BOOK_SPREAD_WARN_CENTS. Guesses
# pending scan_log tuning.
BOOK_SPREAD_OK_CENTS = float(os.environ.get("BOOK_SPREAD_OK_CENTS", "8"))
BOOK_SPREAD_BAD_CENTS = float(os.environ.get("BOOK_SPREAD_BAD_CENTS", "30"))
BOOK_SPREAD_MAX_PENALTY = float(os.environ.get("BOOK_SPREAD_MAX_PENALTY", "0.30"))
BOOK_SPREAD_WARN_CENTS = float(os.environ.get("BOOK_SPREAD_WARN_CENTS", "15"))

# --- boundary-collapse guard: sink one-sided books priced at the 0/1 edge ---
# Complements the dislocated-book guard, which only fires on a MEASURED TWO-SIDED
# book. The residual trap: an effectively-resolved market whose book is strictly
# ONE-SIDED (only asks, or only bids) with the resting side sitting at the 0/1
# boundary — the live book pricing the outcome as decided even while the snapshot
# price still lags. Signature: ask-only with best_ask ≈ 1 (outcome ≈ certain) or
# bid-only with best_bid ≈ 0 (outcome ≈ dead). compute_rating multiplies the
# score by scanner.boundary_quality: full credit while the resting side is ≥
# BOUNDARY_OK_CENTS from its boundary, ramping to BOUNDARY_MAX_PENALTY by
# BOUNDARY_BAD_CENTS. TWO-SIDED books are left to book_spread_quality (so a
# genuine tight longshot isn't double-penalised); price_quality separately
# handles an already-extreme snapshot price. Guesses pending scan_log tuning.
BOUNDARY_OK_CENTS = float(os.environ.get("BOUNDARY_OK_CENTS", "4"))
BOUNDARY_BAD_CENTS = float(os.environ.get("BOUNDARY_BAD_CENTS", "1"))
BOUNDARY_MAX_PENALTY = float(os.environ.get("BOUNDARY_MAX_PENALTY", "0.35"))

# --- zero-volume guard: distrust the rating on markets that haven't traded ---
# A brand-new market has no real price discovery — its snapshot price and thin
# book are unreliable, so the competition/price/book signals the rating rests on
# are noise, and a fresh untraded market can post a fake S. 24h volume is the
# cleanest "is this market real yet" proxy. compute_rating multiplies the score
# by a 0..1 factor (scanner.volume_quality): floor VOLUME_MIN_PENALTY at $0
# traded, ramping to full credit by VOLUME_FULL_USD. Only applies when volume is
# KNOWN — unknown (None, e.g. the rewards overlay unavailable) is left untouched,
# so the guard is a safe no-op until volume actually flows in. VOLUME_FULL_USD=0
# disables it. Guesses pending scan_log tuning. (Volume comes from the rewards
# overlay — see fetch_rewards_overlay; gated on that being verified live.)
VOLUME_FULL_USD = float(os.environ.get("VOLUME_FULL_USD", "1000"))
VOLUME_MIN_PENALTY = float(os.environ.get("VOLUME_MIN_PENALTY", "0.40"))

# --- geopolitical/military shock-risk guard (owner request, 2026-07-12) ----
# Flagged by a market's own request: e.g. "Will the US announce a blockade on
# Iran by July 31?" — an S-tier rating (fat pool, low competition) on a market
# where a real-world military/conflict event can gap the price overnight, any
# day between now and close, independent of anything visible in the book right
# now. This is a DIFFERENT risk axis than price_quality (which only cares about
# 50/50-vs-extreme for LP-mechanics/inventory-symmetry reasons) — a centred,
# tight-book, low-competition Iran-blockade market still carries this risk.
# compute_rating multiplies the score by a flat 0..1 factor
# (scanner.geo_risk_quality / categories.is_geo_risk, keyword-matched against
# the market question — see categories.GEO_RISK_KEYWORDS): 1.0 - GEO_RISK_PENALTY
# when flagged, 1.0 otherwise. Flat (not graded) — grading real-world event
# severity from a question string is guesswork, so this only answers "is this
# the kind of market at all", not "how bad". Penalty 0 disables it. Guess
# pending scan_log tuning / owner feedback on false positives.
GEO_RISK_PENALTY = float(os.environ.get("GEO_RISK_PENALTY", "0.25"))

# --- negRisk structural-competition guard (owner request, Task 9, 2026-07-15) ---
# A neg-risk (multi-outcome, mutually-exclusive) event splits ITS SINGLE reward
# pool across every sibling outcome that's actively being scanned/quoted right
# now (e.g. a 46-candidate election market) — a per-market rating computed as
# if you had the whole pool to yourself is fantasy once the group is large.
# Unlike a volume/age-based penalty (rejected: would also punish a brand-new,
# genuinely low-competition binary market), this only fires when neg_risk is
# true AND the market has 4+ *currently scanned* siblings sharing its
# neg_risk_market_id (see scanner.build_sibling_counts) — a plain Yes/No
# market, including a brand-new zero-competition one, is never touched.
# Multiplier steps down as the sibling count grows (see
# scanner.negrisk_structural_quality): <4 siblings → 1.0 (no penalty),
# 4-9 → NEGRISK_MULT_SMALL, 10-24 → NEGRISK_MULT_MEDIUM, 25+ →
# NEGRISK_MULT_LARGE. Set all three to 1.0 to disable.
NEGRISK_MULT_SMALL = float(os.environ.get("NEGRISK_MULT_SMALL", "0.9"))
NEGRISK_MULT_MEDIUM = float(os.environ.get("NEGRISK_MULT_MEDIUM", "0.75"))
NEGRISK_MULT_LARGE = float(os.environ.get("NEGRISK_MULT_LARGE", "0.55"))
# A brand-new market hasn't had TIME to trade — zero volume there means nothing
# (unlike an old market nobody trades, which IS a real red flag). This is
# actually the opposite of a trap: a freshly-listed market with zero competition
# and an active pool is exactly what the detector should surface. So a market
# younger than VOLUME_GRACE_HOURS is exempt from the zero-volume guard entirely
# (volume_quality returns 1.0) regardless of its volume_24hr. Needs a known
# `created_at` (from the rewards overlay) to apply; unknown age gets no grace
# (falls through to the normal volume-based haircut). 0 disables the grace period.
VOLUME_GRACE_HOURS = float(os.environ.get("VOLUME_GRACE_HOURS", "24"))
# `/rewards/markets/multi` (source of volume + competitiveness) is the FULL
# market list — tens of thousands, 100/page — so we can't paginate it whole.
# Instead we fetch it sorted by volume ASCENDING and stop once a page clears
# VOLUME_FULL_USD (beyond that the guard gives full credit anyway, so the exact
# number is irrelevant). This caps the pages: covers the lowest-volume markets
# (the guard's actual targets) cheaply. Safety bound on pages if the threshold
# is never reached.
OVERLAY_MULTI_MAX_PAGES = int(os.environ.get("OVERLAY_MULTI_MAX_PAGES", "20"))
# Hard wall-clock budget for the WHOLE rewards overlay fetch (both sources).
# The overlay runs inside the shared cache-refresh lock, so it must never block
# scans for long — if the API is slow/rate-limited (429 backoffs stack up), we
# stop early and return whatever we gathered. Partial overlay is safe: unknown
# volume → guard no-op, unfetched pool → native-pool fallback.
OVERLAY_TIME_BUDGET_SEC = float(os.environ.get("OVERLAY_TIME_BUDGET_SEC", "28"))
# The overlay (pool / volume / competitiveness) changes SLOWLY and is expensive
# to fetch (sorted /multi is ~2.8s/page). So it's cached separately from the
# fast market cache and only re-fetched this often — the frequent ~SCAN_INTERVAL
# market refreshes reuse it instead of paying the overlay cost every time. Last
# good overlay is kept if a refresh returns empty.
OVERLAY_TTL_SEC = int(os.environ.get("OVERLAY_TTL_SEC", "900"))  # 15 min

# Competition level thresholds (multiples of min_size) for the UI label.
# Maps to Polymarket's own "Comp." labels: Low / Mild / Medium / High / Intense.
# Thresholds are relative to min_size so they scale naturally across markets
# (a 20-share market and a 500-share market have very different absolute depths).
COMP_LOW_X    = float(os.environ.get("COMP_LOW_X",    "3"))    # <= 3× → Low
COMP_MILD_X   = float(os.environ.get("COMP_MILD_X",   "15"))   # <= 15× → Mild
COMP_MEDIUM_X = float(os.environ.get("COMP_MEDIUM_X", "50"))   # <= 50× → Medium
COMP_HIGH_X   = float(os.environ.get("COMP_HIGH_X",   "150"))  # <= 150× → High
                                                                 # > 150× → Intense
# Multiplier applied to the share component for "Low" competition (small
# positive depth). Low > None in priority because a live quote confirms the
# market is healthy; this lift makes that preference explicit in the rating.
COMP_LOW_LIFT = float(os.environ.get("COMP_LOW_LIFT", "1.15"))
                                                                 # >  50× → Intense

# --- size priority: direct preference for a lower min_size (fewer shares) ---
# efficiency/access already discount a bigger min_size through the capital
# proxy, but only weakly (saturating curve) and can be outweighed by earning/
# share when a bigger min_size happens to sit on a bigger pool or capture a
# bigger absolute slice of fixed competition. scanner.size_priority_quality is
# a plain, monotonically decreasing function of min_size alone (0..1): full
# credit as min_size → 0, ~0.5 at SIZE_PRIORITY_K shares, decaying smoothly (no
# hard floor) beyond it. SIZE_PRIORITY_POW shapes the decay rate (<1 = gentler
# tail so very large sizes aren't crushed to ~0, keeping the overall rating
# still earnings-aware, not a pure shares-ascending sort). SIZE_PRIORITY_K ≤ 0
# disables the factor (returns 1.0). Guess pending scan_log tuning.
SIZE_PRIORITY_K = float(os.environ.get("SIZE_PRIORITY_K", "100"))
SIZE_PRIORITY_POW = float(os.environ.get("SIZE_PRIORITY_POW", "0.7"))

# How many orderbook fetches may run concurrently. The competition pass is
# purely network-bound, so fetching books in parallel (bounded) makes /scan
# many times faster without hammering the API.
BOOK_CONCURRENCY = int(os.environ.get("BOOK_CONCURRENCY", "8"))

# Orderbooks are fetched via the batched POST /books endpoint — this many token
# ids per request. One request covers the whole MAX_BOOKS_PER_SCAN pass at the
# default, collapsing dozens of single GET /book round-trips into one.
BOOKS_BATCH_SIZE = int(os.environ.get("BOOKS_BATCH_SIZE", "50"))

# Event title/slug for a market barely change, so cache Gamma event_info
# lookups this long. Avoids re-fetching the same event for every user and
# every scan cycle (the per-card enrich pass is otherwise the heaviest Gamma load).
EVENT_INFO_TTL_SEC = int(os.environ.get("EVENT_INFO_TTL_SEC", "3600"))  # 1h

# --- rating instrumentation (background scan_log) ---
# Periodically snapshot the top markets-by-rating to a DB table so the rating
# formula's constants can later be tuned against real data instead of by feel.
# Read-only research feed; never touched by the user-facing flow.
SCAN_LOG_ENABLED = os.environ.get("SCAN_LOG_ENABLED", "1") not in ("0", "false", "False", "")
LOG_INTERVAL_SEC = int(os.environ.get("LOG_INTERVAL_SEC", "3600"))   # snapshot hourly
LOG_TOP_N = int(os.environ.get("LOG_TOP_N", "100"))                  # rows per snapshot
LOG_RETENTION_DAYS = int(os.environ.get("LOG_RETENTION_DAYS", "30")) # prune older rows



@dataclass
class Filters:
    """Per-user market filters. Mirrors Polymarket's Rewards UI columns."""
    min_lp_pool: float = 1.0       # Reward: min daily pool in USD
    max_spread: float = 5.0        # Max Spread: only markets requiring <= this many cents
    max_min_shares: float = 1000.0 # Min Shares: only markets whose min order size <= this
    min_price: float = 0.05        # Price: outcome midpoint lower bound
    max_price: float = 0.95        # Price: outcome midpoint upper bound
    min_rating: float = 0.0        # hide markets scoring below this rating (0 = no filter)
    min_hours_to_close: float = 0.0  # drop markets closing sooner than this (0 = ignore)
    min_expected_payout: float = 0.0  # drop markets whose est_daily payout is below this $/day (0 = ignore)
    max_competition: float = 0.0   # competition ceiling (0=off, 1=None,2=Low,3=Mild,4=Medium,5=High)
    enabled: bool = True           # alerts on/off
    category: str = ""             # only this category ("" = all categories)
    term: str = ""                 # duration group key (see TERMS); "" = any
    top_n: int = 5                 # how many opportunities to show (5/10/15/20)
    # Digest cadence: how often the alert board is refreshed/re-alerted for this
    # user, in seconds. The board is one self-updating message (edited in place
    # on quiet refreshes, re-posted only when a genuinely new market appears) —
    # so a short interval no longer floods the chat. Default 30 min.
    alert_interval_sec: float = 1800.0

    def to_dict(self) -> dict:
        return asdict(self)


# Duration groups by time-to-close. key -> (label, emoji, min_hours, max_hours).
# min_hours None = unbounded below; max_hours None = unbounded above.
# The "open" group also captures markets with an unknown end date.
TERMS: dict[str, tuple[str, str, float | None, float | None]] = {
    "soon":   ("Closing soon", "⚡", None, 6.0),       # < 6h (incl. in-play / expired)
    "short":  ("Short",        "📅", 6.0, 72.0),       # 6h – 3 days
    "medium": ("Medium",       "🗓", 72.0, 336.0),     # 3 – 14 days
    "long":   ("Long",         "📆", 336.0, 1440.0),   # 2 weeks – 2 months
    "open":   ("Open-ended",   "♾", 1440.0, None),    # > 2 months / no end date
}
TERM_ORDER = ["soon", "short", "medium", "long", "open"]


def term_label(key: str) -> str:
    # No per-band emoji: the duration name is the meaning. A single shared 🗓
    # marker is added in the keyboard for visual consistency.
    spec = TERMS.get(key)
    return spec[0] if spec else "Any"


DEFAULT_FILTERS = Filters()

# Built-in presets the user can apply.
PRESETS = {
    # Smallest possible footprint: minimal qualifying order size (the real
    # capital lever in LP — two-sided quoting locks ~min_size $ regardless of
    # price) and the widest reward zone (easiest to stay scoring). Note: the
    # price band is deliberately the full default range, NOT a cheap-outcome cap
    # — since capital is ~min_size $ at ANY price, restricting to low prices
    # saved nothing and actively excluded the coin-flip (~0.50) daily "Up/Down"
    # markets that ARE the low-bankroll bread-and-butter. No rating floor so
    # those tiny daily pools aren't filtered out; results are still sorted by
    # rating, whose share component already favours low competition.
    # (Competition is no longer a standalone filter.)
    "low-bankroll": Filters(min_lp_pool=1, max_spread=5, max_min_shares=50),
    "balanced": Filters(min_lp_pool=10, max_spread=4, max_min_shares=500,
                        min_price=0.10, max_price=0.90, min_rating=52),
    "high-pool": Filters(min_lp_pool=200, max_spread=4, max_min_shares=2000,
                         min_price=0.10, max_price=0.90, min_rating=66),
}

# Maximally permissive filter used only by the background scan_log snapshot, so
# the research feed spans the whole reward sector (not one user's preferences).
LOG_FILTERS = Filters(min_lp_pool=0.0, max_spread=100.0, max_min_shares=1e12,
                      min_price=0.0, max_price=1.0, min_rating=0.0)
