"""Canonical market categories derived from Polymarket tag lists.

Polymarket markets carry a freeform list of ~1000 distinct tags. We collapse
them into a small, stable set of top-level categories so a user can filter to
"just the kind of markets I trade". Matching is priority-ordered: the first
category whose keyword hits a tag wins (so e.g. an Esports market that also
carries the "Sports" tag is classified as Esports).
"""
from __future__ import annotations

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


def is_valid(name: str) -> bool:
    """True for a usable filter value ('' = all, or a known category)."""
    return name == ALL or name in CATEGORY_NAMES
