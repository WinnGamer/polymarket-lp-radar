"""Shared market, book and reward overlay caches."""

from __future__ import annotations

import asyncio
import time
from dataclasses import asdict

from .. import config
from ..polymarket import (
    Market,
    Polymarket,
    apply_rewards_overlay,
    book_best,
    book_spread,
    book_state,
)
from ..shared_cache import shared_cache
from .markets import Opportunity

# ---------------------------------------------------------------------------
# Detector cache — shared inside one process.  Metadata and books have
# independent TTLs: the former is a large, slow sweep; the latter is the live
# component of the displayed price, spread and competition.
# ---------------------------------------------------------------------------

_cached_markets: list[Market] = []
_cache_competition: dict[str, float | None] = {}  # token_id -> competition
_cache_ts: float = 0.0  # market metadata fetch time (monotonic)
_book_cache_ts: float = 0.0
_cache_lock: asyncio.Lock | None = None

# Overlay cache (pool / volume / competitiveness) — refreshed on its OWN slow TTL
# (OVERLAY_TTL_SEC), separate from the fast market cache, because the sorted
# /multi fetch is expensive (~2.8s/page). Most market refreshes reuse this.
_cached_overlay: dict[str, dict] = {}
_cache_overlay_ts: float = 0.0


async def _get_overlay(pm: Polymarket) -> dict[str, dict]:
    """Return the rewards overlay, re-fetching only when older than the TTL.

    Keeps the last good overlay if a refresh yields nothing, so a transient
    empty/slow fetch never wipes the pool/volume enrichment.
    """
    global _cached_overlay, _cache_overlay_ts
    stale = time.monotonic() - _cache_overlay_ts > config.OVERLAY_TTL_SEC
    if not _cached_overlay:
        saved = await shared_cache().get("rewards-overlay")
        if saved and isinstance(saved.get("value"), dict):
            fetched_at = float(saved.get("fetched_at") or 0)
            age = max(0.0, time.time() - fetched_at)
            if age <= config.OVERLAY_TTL_SEC:
                _cached_overlay = saved["value"]
                _cache_overlay_ts = time.monotonic() - age
                stale = False
    if stale or not _cached_overlay:
        ov = await pm.fetch_rewards_overlay()
        if ov:
            _cached_overlay = ov
            _cache_overlay_ts = time.monotonic()
            await shared_cache().set(
                "rewards-overlay", {"fetched_at": time.time(), "value": ov}, config.OVERLAY_TTL_SEC
            )
        elif stale:
            # nothing came back but we tried — avoid hammering until next TTL
            _cache_overlay_ts = time.monotonic()
    return _cached_overlay


# The board and the farm monitor share one ranked list per cache generation.
_rated_opps: list["Opportunity"] = []
_rated_opps_gen: tuple[float, float] | None = None


def _cache_generation() -> tuple[float, float]:
    """Version of the two cache components used to build rated opportunities."""
    return _cache_ts, _book_cache_ts


def cache_ages() -> dict[str, float | None]:
    """Return detector cache ages for persisted research snapshots.

    This is observability only.  In particular, it is not exposed to the paid
    quoter and cannot make an order-placement decision from cached data.
    """
    now = time.monotonic()
    return {
        "market": None if _cache_ts <= 0 else max(0.0, now - _cache_ts),
        "book": None if _book_cache_ts <= 0 else max(0.0, now - _book_cache_ts),
    }


def _get_lock() -> asyncio.Lock:
    global _cache_lock
    if _cache_lock is None:
        _cache_lock = asyncio.Lock()
    return _cache_lock


async def _refresh_books(pm: Polymarket) -> None:
    """Refresh only the bounded live-book pass for cached market metadata."""
    global _cache_competition, _book_cache_ts, _rated_opps_gen

    # Do not let a previously measured book masquerade as current after its
    # 30-second TTL.  scan() can still measure extra filtered candidates in the
    # same generation, but all old competition values are discarded first.
    _cache_competition = await _gather_competition(pm, _cached_markets[: config.MAX_BOOKS_PER_SCAN])
    _book_cache_ts = time.monotonic()
    _rated_opps_gen = None


async def _refresh_cache(pm: Polymarket) -> None:
    """Fetch all reward markets, then take a fresh bounded orderbook pass.

    Results are stored in module-level cache so multiple users in the same
    alert cycle share a single API sweep rather than each triggering one.
    """
    global _cached_markets, _cache_ts, _rated_opps_gen

    markets = await pm.fetch_reward_markets()

    # Overlay the richer /rewards/markets data (total pool incl. sponsors,
    # Polymarket's own competitiveness score, remaining budget) onto each
    # market. Best-effort: an empty overlay leaves native-pool behaviour intact.
    overlay = await _get_overlay(pm)  # slow, so cached on its own TTL
    if overlay:
        for m in markets:
            rec = overlay.get(m.condition_id)
            if rec:
                apply_rewards_overlay(m, rec)

    # Sort by the effective (total) pool descending so the (bounded) book pass
    # hits the most promising markets first — sponsored markets included.
    markets.sort(key=lambda m: m.effective_pool, reverse=True)

    _cached_markets = markets
    _cache_ts = time.monotonic()
    _rated_opps_gen = None
    # Persist only public metadata.  Book/fill/order state stays out of Redis;
    # each process always takes its own fresh book pass before display/rating.
    await shared_cache().set(
        "markets",
        {"fetched_at": time.time(), "markets": [asdict(m) for m in _cached_markets]},
        config.MARKET_CACHE_TTL_SEC,
    )
    await _refresh_books(pm)


async def _restore_shared_markets() -> bool:
    """Warm public market metadata from Redis after a process restart."""
    global _cached_markets, _cache_ts
    saved = await shared_cache().get("markets")
    if not saved or not isinstance(saved.get("markets"), list):
        return False
    try:
        age = max(0.0, time.time() - float(saved.get("fetched_at") or 0))
        if age > config.MARKET_CACHE_TTL_SEC:
            return False
        markets = [Market(**item) for item in saved["markets"] if isinstance(item, dict)]
    except (TypeError, ValueError):
        return False
    if not markets:
        return False
    # Dynamic orderbook fields could have been serialized just before a restart;
    # clear them so they cannot be mistaken for fresh before _refresh_books().
    for m in markets:
        m.book_spread = m.book_state = m.best_bid = m.best_ask = None
    _cached_markets = markets
    _cache_ts = time.monotonic() - age
    return True


async def _gather_competition(pm: Polymarket, markets: list[Market]) -> dict[str, float | None]:
    """Compute competition for many markets from a single batched book fetch.

    All orderbooks are pulled in one (chunked) ``POST /books`` call, then the
    in-zone resting size is measured locally per market — turning dozens of
    single ``GET /book`` round-trips into one request. This is the main network
    win for the scan/alert loop.
    """
    books = await pm.get_books([m.token_id_yes for m in markets])
    out: dict[str, float | None] = {}
    for m in markets:
        book = books.get(m.token_id_yes)
        # Distance-weighted (quadratic, matches Polymarket's real scoring
        # rule) rather than a flat share sum — see Polymarket.zone_score.
        # Drives display_competition, the rating's share/capture math, AND
        # est_daily (the "~$/day you" card figure), so all three now reason
        # about the same realistic "how much this actually competes" number.
        out[m.token_id_yes] = await pm.zone_score(m, book=book)
        # Capture the live top-of-book spread + sidedness + best prices from the
        # same fetch (best prices feed the boundary-collapse guard).
        m.book_spread = book_spread(book)
        m.book_state = book_state(book)
        m.best_bid, m.best_ask = book_best(book)
        # `/sampling-markets` token prices can lag the live orderbook by a
        # material amount during fast markets.  The same book already fetched
        # for competition is authoritative for the displayed/rated price too.
        # Keep the snapshot fallback only for one-sided/empty books, where a
        # live midpoint cannot be formed.
        if m.best_bid is not None and m.best_ask is not None:
            m.price = (m.best_bid + m.best_ask) / 2.0
    return out


async def get_cached_markets(
    pm: Polymarket, max_age: float | None = None
) -> tuple[list[Market], dict[str, float | None]]:
    """Return cached markets with metadata and live-book TTLs enforced.

    ``max_age`` is an optional stricter book age for an interactive scan.  It
    never causes an unnecessary full metadata sweep; a cold metadata cache
    always fetches, of course.
    """
    book_max_age = config.BOOK_CACHE_TTL_SEC
    if max_age is not None:
        book_max_age = min(book_max_age, max_age)
    lock = _get_lock()
    async with lock:
        if not _cached_markets:
            await _restore_shared_markets()
        now = time.monotonic()
        if not _cached_markets or now - _cache_ts > config.MARKET_CACHE_TTL_SEC:
            await _refresh_cache(pm)
        elif now - _book_cache_ts > book_max_age:
            await _refresh_books(pm)
    return _cached_markets, _cache_competition


async def _ensure_competition(
    pm: Polymarket, candidates: list[Market], comp_map: dict[str, float | None], limit: int
) -> None:
    """Fetch orderbook competition for candidates missing it (capped).

    The shared cache only books the top markets *by raw pool*; markets that
    pass a user's filters but rank lower would otherwise show comp n/a and get
    an inflated estimate. We fill those in on demand (highest-pool first) so
    the ratings the user sees rest on real data. Results land in the shared
    comp_map, benefiting every user this cycle.
    """
    todo: list[Market] = []
    for m in sorted(candidates, key=lambda x: x.effective_pool, reverse=True):
        if len(todo) >= limit:
            break
        if m.token_id_yes in comp_map:
            continue
        todo.append(m)
    if todo:
        comp_map.update(await _gather_competition(pm, todo))


async def ranking_snapshot(pm: Polymarket):
    """Read the generation, market list and book map under the same lock."""
    await get_cached_markets(pm)
    async with _get_lock():
        version = _cache_generation()
        ready = _rated_opps if _rated_opps_gen == version else None
        return version, ready, list(_cached_markets) if not ready else [], _cache_competition


async def publish_ranking(version: tuple[float, float], opps: list[Opportunity]) -> None:
    """Discard a late result if another scan refreshed the source data."""
    global _rated_opps, _rated_opps_gen
    async with _get_lock():
        if _cache_generation() == version:
            _rated_opps = opps
            _rated_opps_gen = version
