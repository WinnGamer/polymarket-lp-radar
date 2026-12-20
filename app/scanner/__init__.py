"""Public detector API."""

from .cache import cache_ages, get_cached_markets
from .competition import capture_share, effective_competition, estimate_daily
from .engine import scan, scan_fresh, scan_rated
from .filters import coarse_pass, filter_opportunities, matches_term, passes_competition
from .markets import Opportunity, dedupe_by_event, enrich_events
from .rating import (
    RATING_FORMULA_VERSION,
    book_spread_quality,
    boundary_quality,
    build_sibling_counts,
    compute_rating,
    geo_risk_quality,
    negrisk_structural_quality,
    payout_gate,
    price_quality,
    rating_tier,
    size_priority_quality,
    volume_quality,
)

__all__ = [
    "Opportunity",
    "RATING_FORMULA_VERSION",
    "book_spread_quality",
    "boundary_quality",
    "build_sibling_counts",
    "cache_ages",
    "capture_share",
    "coarse_pass",
    "compute_rating",
    "dedupe_by_event",
    "effective_competition",
    "enrich_events",
    "estimate_daily",
    "filter_opportunities",
    "geo_risk_quality",
    "get_cached_markets",
    "matches_term",
    "negrisk_structural_quality",
    "passes_competition",
    "payout_gate",
    "price_quality",
    "rating_tier",
    "scan",
    "scan_fresh",
    "scan_rated",
    "size_priority_quality",
    "volume_quality",
]
