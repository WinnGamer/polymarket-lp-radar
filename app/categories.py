"""Canonical market categories derived from Polymarket tag lists.

Polymarket markets carry a freeform list of ~1000 distinct tags. We collapse
them into a small, stable set of top-level categories so a user can filter to
"just the kind of markets I trade". Matching is priority-ordered: the first
category whose keyword hits a tag wins (so e.g. an Esports market that also
carries the "Sports" tag is classified as Esports).
"""
from __future__ import annotations

import re

# (display name, emoji, lowercase keywords). Short keywords (<4 chars, e.g.
# "ai", "btc", "f1") must match a tag *exactly* to avoid false hits inside
# words like "campaign" or "Ukraine"; longer keywords match as a substring.
CATEGORIES: list[tuple[str, str, tuple[str, ...]]] = [
    ("Esports", "🎮", ("esports", "cs2", "counter-strike", "league of legends",
                       "valorant", "dota", "rocket league", "call of duty",
                       "overwatch")),
    ("Sports", "🏟", ("sports", "soccer", "football", "baseball", "basketball",
                      "mlb", "nba", "nfl", "nhl", "hockey", "tennis", "golf",
                      "ufc", "mma", "boxing", "cricket", "formula 1", "f1",
                      "world cup", "la liga", "premier league",
                      "champions league", "serie a", "bundesliga", "ncaa")),
    ("Crypto", "₿", ("crypto", "bitcoin", "ethereum", "solana", "memecoin",
                     "btc", "eth")),
    ("Weather", "🌦", ("weather", "temperature", "hurricane")),
    ("Science", "🔬", ("science", "space", "spacex", "nasa", "climate",
                       "pandemic")),
    ("Tech & AI", "🤖", ("tech", "big tech", "artificial intelligence", "ai")),
    ("Finance", "💹", ("finance", "equities", "stocks", "fed", "inflation",
                       "economy", "fdv", "pre-market", "pyth", "earnings",
                       "commodities", "oil", "gold")),
    ("Politics", "🏛", ("politics", "election", "midterm", "primar", "trump",
                        "senate", "governor", "congress", "president",
                        "geopolit", "democrat", "republican", "dnc", "rnc",
                        "war", "middle east")),
    ("Culture", "🎬", ("culture", "celebrit", "music", "movie", "oscars",
                       "grammys", "awards", "entertainment", "youtube",
                       "netflix")),
]

OTHER = "Other"
ALL = ""  # empty filter value = no category restriction

# Order shown in the picker; "Other" is the catch-all bucket.
CATEGORY_NAMES: list[str] = [name for name, _e, _kw in CATEGORIES] + [OTHER]

_EMOJI: dict[str, str] = {name: emoji for name, emoji, _ in CATEGORIES}
_EMOJI[OTHER] = "📌"


def categorize(tags) -> str:
    """Return the canonical category for a market's raw tag list."""
    low = [str(t).lower() for t in (tags or [])]
    for name, _emoji, kws in CATEGORIES:
        for t in low:
            for kw in kws:
                if kw == t or (len(kw) >= 4 and kw in t):
                    return name
    return OTHER


def emoji_for(name: str) -> str:
    return _EMOJI.get(name, "📌")


# --- geopolitical/military shock-risk flag (owner request, 2026-07-12) -----
# Deliberately narrower than the "Politics" category above (which also catches
# elections/appointments — slower-moving, scheduled events, not this kind of
# risk). This targets a different failure mode entirely: a sudden real-world
# military/conflict event (a strike, an invasion, a blockade...) can gap an
# LP's resting price overnight, any day, regardless of how the book looks
# right now. `price_quality` already prefers centred (~50/50) markets for
# LP-MECHANICS reasons (symmetric inventory) — it has no opinion on this kind
# of tail/event risk, hence a separate flag. Matched against the market
# QUESTION TEXT (not tags — Market doesn't carry raw tags, only the collapsed
# category), whole-word/phrase so "war" doesn't fire on "award"/"reward" etc.
GEO_RISK_KEYWORDS: tuple[str, ...] = (
    "war", "invasion", "invade", "blockade", "airstrike", "air strike",
    "missile", "nuclear", "troops", "ceasefire", "martial law", "coup",
    "assassinate", "assassination", "annex", "annexation",
    "military strike", "military action", "ground invasion", "declare war",
)

_GEO_RISK_PATTERNS = [re.compile(r"\b" + re.escape(kw) + r"\b") for kw in GEO_RISK_KEYWORDS]


def is_geo_risk(question: str) -> bool:
    """True if a market's question text signals elevated geopolitical/military
    shock risk (see GEO_RISK_KEYWORDS docstring above)."""
    q = (question or "").lower()
    return any(p.search(q) for p in _GEO_RISK_PATTERNS)

