"""Async Polymarket API client (public endpoints only — read-only, no keys).

Primary source is the CLOB `/sampling-markets` endpoint, which lists exactly the
markets currently being sampled for liquidity rewards (the whole LP sector),
with each market's reward config, token prices and slug inline.
"""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx

from . import config
from .categories import categorize

log = logging.getLogger("lpradar.polymarket")

# Status codes worth retrying (rate-limit + transient server errors).
_RETRY_STATUS = {429, 500, 502, 503, 504}


class RequestLimiter:
    """Shared token bucket for public Polymarket REST traffic."""

    def __init__(self, per_second: float, burst: int):
        if per_second <= 0:
            raise ValueError("per_second must be positive")
        if burst < 1:
            raise ValueError("burst must be at least 1")
        self.per_second = per_second
        self.burst = burst
        self._tokens = float(burst)
        self._updated_at = time.monotonic()
        self._blocked_until = 0.0
        self._lock = asyncio.Lock()
        self.waits = 0
        self.wait_seconds = 0.0

    async def acquire(self) -> None:
        while True:
            async with self._lock:
                now = time.monotonic()
                elapsed = max(now - self._updated_at, 0.0)
                self._tokens = min(self.burst, self._tokens + elapsed * self.per_second)
                self._updated_at = now
                cooldown = max(self._blocked_until - now, 0.0)
                token_wait = max((1.0 - self._tokens) / self.per_second, 0.0)
                wait_for = max(cooldown, token_wait)
                if wait_for <= 0:
                    self._tokens -= 1.0
                    return
                self.waits += 1
                self.wait_seconds += wait_for
            await asyncio.sleep(wait_for)

    def apply_retry_after(self, value: str | None, fallback: float) -> float:
        """Block new requests for Retry-After seconds, capped at one minute."""
        try:
            delay = float(value) if value is not None else fallback
        except (TypeError, ValueError):
            delay = fallback
        delay = min(max(delay, 0.0), 60.0)
        self._blocked_until = max(self._blocked_until, time.monotonic() + delay)
        return delay


# Sentinel so competition_in_zone can tell "no book passed, go fetch it" apart
# from "book passed but it was None/empty" (→ n/a).
_UNSET = object()


@dataclass
class Market:
    condition_id: str
    question: str
    slug: str
    pool: float          # native daily reward rate, USD/day (from /sampling-markets)
    max_spread: float    # reward-eligible spread from midpoint, cents
    min_size: float      # min order size to qualify, shares
    price: float         # current "Yes" outcome price (0..1)
    token_id_yes: str
    category: str = ""   # canonical top-level category (see categories.py)
    end_date: float = 0.0  # market close time, epoch seconds (0 = unknown)
    neg_risk: bool = False  # multi-outcome (neg-risk) market — needed for PAID order routing
    # Shared group id across every mutually-exclusive outcome of one neg-risk
    # event (e.g. all ~46 candidates in an election-style market). Free on
    # every /sampling-markets scan — lets us count how many *actively
    # reward-eligible* siblings a market has (see scanner.build_sibling_counts /
    # negrisk_structural_quality) without any extra API calls. "" when unset
    # or when neg_risk is False (plain binary markets are never affected).
    neg_risk_market_id: str = ""
    # Enriched from /rewards/markets/* (optional — set to sensible defaults when
    # the enrichment call fails or a market isn't in the rewards response).
    total_pool: float = 0.0        # native + sponsored daily rate; 0 → fall back to pool
    api_competition: float | None = None  # Polymarket's market_competitiveness score
    remaining_reward: float | None = None  # remaining budget (fixed-budget programs)
    volume_24hr: float | None = None  # 24h traded volume USD (from rewards overlay; None=unknown)
    # Live top-of-book spread (best_ask-best_bid, price units), set during the
    # competition pass from the same book fetch. None = book not fetched/one side
    # empty. Display-only (the actual market spread, NOT the reward max_spread).
    book_spread: float | None = None
    # Book sidedness from the same fetch: two_sided / bid_only / ask_only / empty
    # (None = not fetched). Lets the card show 'bid-only'/'ask-only' when there's
    # no two-sided spread, instead of dropping the field.
    book_state: str | None = None
    # Live best bid / best ask (price units), set during the competition pass.
    # Feed the boundary-collapse guard: a one-sided book with the resting side
    # at the 0/1 edge = the live book pricing the outcome as decided. None = that
    # side is empty / the book wasn't fetched.
    best_bid: float | None = None
    best_ask: float | None = None
    created_at: float = 0.0  # market creation time, epoch seconds (0 = unknown;
    # from rewards overlay `created_at`). Lets a brand-new market get a grace
    # period on the zero-volume guard — it hasn't had TIME to trade yet, which
    # is different from an old market nobody trades (see volume_quality).

    @property
    def effective_pool(self) -> float:
        """Total daily pool including sponsored rewards (falls back to native pool)."""
        return self.total_pool if self.total_pool > 0 else self.pool


def _pool(rewards: dict[str, Any]) -> float:
    total = 0.0
    for rate in (rewards.get("rates") or []):
        try:
            total += float(rate.get("rewards_daily_rate") or 0)
        except (TypeError, ValueError):
            pass
    return total


def _safe_float(v: Any) -> float | None:
    """Return float(v) or None when v is None/unparseable."""
    if v is None:
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _parse_end(value: Any) -> float:
    """Parse an ISO8601 end date (e.g. '2026-06-17T00:00:00Z') to epoch secs.

    Returns 0.0 when missing/unparseable so callers treat it as 'unknown'
    rather than 'expired'.
    """
    if not value:
        return 0.0
    try:
        s = str(value).replace("Z", "+00:00")
        return datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return 0.0


def _best_price(levels: list[dict[str, Any]], pick) -> float | None:
    """Best price across one book side (pick=max for bids, min for asks)."""
    prices = []
    for lvl in levels:
        try:
            prices.append(float(lvl["price"]))
        except (KeyError, TypeError, ValueError):
            continue
    return pick(prices) if prices else None


def _midpoint(bids: list[dict[str, Any]], asks: list[dict[str, Any]],
              fallback: float) -> float:
    """Live midpoint (best_bid + best_ask)/2; ``fallback`` if a side is empty."""
    best_bid = _best_price(bids, max)
    best_ask = _best_price(asks, min)
    if best_bid is not None and best_ask is not None:
        return (best_bid + best_ask) / 2.0
    return fallback


def book_spread(book: Any) -> float | None:
    """Live top-of-book spread (best_ask - best_bid) in price units, or None.

    This is the ACTUAL market spread a taker crosses — distinct from a market's
    reward ``max_spread`` (the eligible zone width). Returns None when the book
    is missing or a side is empty, and clamps a (degenerate) crossed book to 0.
    """
    if not book:
        return None
    best_bid = _best_price(book.get("bids") or [], max)
    best_ask = _best_price(book.get("asks") or [], min)
    if best_bid is None or best_ask is None:
        return None
    return max(best_ask - best_bid, 0.0)


def book_state(book: Any) -> str | None:
    """Which sides of the book carry resting orders, or None if not fetched.

    Returns ``"two_sided"`` (both sides), ``"bid_only"`` / ``"ask_only"`` (one
    side empty), or ``"empty"`` (fetched but nothing on either side). Lets the
    card label a one-sided market (where no two-sided spread exists) with the
    side that's actually resting, instead of hiding the field.
    """
    if not book:
        return None
    has_bid = _best_price(book.get("bids") or [], max) is not None
    has_ask = _best_price(book.get("asks") or [], min) is not None
    if has_bid and has_ask:
        return "two_sided"
    if has_bid:
        return "bid_only"
    if has_ask:
        return "ask_only"
    return "empty"


def book_best(book: Any) -> tuple[float | None, float | None]:
    """Return ``(best_bid, best_ask)`` prices from a book, each None if empty.

    Feeds the boundary-collapse guard (a one-sided book whose resting side sits
    at the 0/1 edge = the market pricing the outcome as decided).
    """
    if not book:
        return None, None
    return (_best_price(book.get("bids") or [], max),
            _best_price(book.get("asks") or [], min))


def _yes_token(tokens: list[dict[str, Any]]) -> dict[str, Any] | None:
    for t in tokens:
        if str(t.get("outcome", "")).lower() == "yes":
            return t
    return tokens[0] if tokens else None


def normalize(raw: dict[str, Any]) -> Market | None:
    if not raw.get("accepting_orders", True) or raw.get("closed"):
        return None
    rewards = raw.get("rewards") or {}
    pool = _pool(rewards)
    if pool <= 0:
        return None
    yes = _yes_token(raw.get("tokens") or [])
    if not yes:
        return None
    try:
        price = float(yes.get("price"))
    except (TypeError, ValueError):
        return None
    return Market(
        condition_id=str(raw.get("condition_id") or ""),
        question=raw.get("question") or "(no title)",
        slug=raw.get("market_slug") or "",
        pool=pool,
        max_spread=float(rewards.get("max_spread") or 0),
        min_size=float(rewards.get("min_size") or 0),
        price=price,
        token_id_yes=str(yes.get("token_id") or ""),
        category=categorize(raw.get("tags")),
        end_date=_parse_end(raw.get("end_date_iso")),
        neg_risk=bool(raw.get("neg_risk") or False),
        neg_risk_market_id=str(raw.get("neg_risk_market_id") or ""),
    )


def apply_rewards_overlay(m: Market, data: dict[str, Any]) -> None:
    """Merge enrichment fields from /rewards/markets/* into ``m`` in place.

    ``/sampling-markets`` only carries the *native* daily reward rate and no
    competitiveness score. The richer rewards endpoints add the sponsored
    portion of the pool, Polymarket's own ``market_competitiveness`` value, and
    the remaining budget for fixed-budget programs. This helper is deliberately
    tolerant: it only overwrites a field when the overlay actually provides a
    usable value, so a partial/renamed response degrades gracefully rather than
    zeroing out good sampling data.
    """
    total = _safe_float(data.get("total_daily_rate"))
    if total is None:
        # Some shapes expose the breakdown instead of the precomputed total.
        native = _safe_float(data.get("native_daily_rate"))
        spon = _safe_float(data.get("sponsored_daily_rate"))
        if native is not None or spon is not None:
            total = (native or 0.0) + (spon or 0.0)
    if total is not None and total > 0:
        m.total_pool = total

    comp = _safe_float(data.get("market_competitiveness"))
    if comp is not None and comp > 0:
        m.api_competition = comp

    rem = _safe_float(data.get("remaining_reward_amount"))
    if rem is None:
        rem = _safe_float(data.get("remaining_reward"))
    if rem is not None:
        m.remaining_reward = rem

    # 24h traded volume — the zero-volume-trap signal (see scanner.volume_quality).
    # Field name confirmed live on /rewards/markets/multi (2026-07-07).
    vol = _safe_float(data.get("volume_24hr"))
    if vol is None:
        vol = _safe_float(data.get("volume24hr"))
    if vol is None:
        vol = _safe_float(data.get("volume_24h"))
    if vol is not None:
        m.volume_24hr = vol

    # Market creation time — seen live on /rewards/markets/multi as `created_at`
    # (ISO8601). Gives a brand-new market a grace period on the zero-volume
    # guard: it hasn't had TIME to trade yet, unlike an old market nobody trades.
    created = _parse_end(data.get("created_at"))
    if created > 0:
        m.created_at = created


class Polymarket:
    def __init__(self, timeout: float = 25.0, event_ttl: float | None = None,
                 *, requests_per_sec: float | None = None, burst: int | None = None):
        self._client = httpx.AsyncClient(timeout=timeout, headers={"User-Agent": "lp-radar"})
        self._event_ttl = config.EVENT_INFO_TTL_SEC if event_ttl is None else event_ttl
        # market_slug -> (cached_at_monotonic, (event_title, event_slug))
        self._event_cache: dict[str, tuple[float, tuple[str, str]]] = {}
        # Count of HTTP round-trips issued — used by the book-batch benchmark.
        self.requests = 0
        self._limiter = RequestLimiter(
            config.API_MAX_REQUESTS_PER_SEC if requests_per_sec is None else requests_per_sec,
            config.API_BURST_REQUESTS if burst is None else burst,
        )
        self._response_statuses: dict[int, int] = {}

    def request_metrics(self) -> dict[str, int | float]:
        """Lightweight counters for logs/diagnostics; no user-facing noise."""
        return {
            "requests": self.requests,
            "rate_limit_waits": self._limiter.waits,
            "rate_limit_wait_seconds": round(self._limiter.wait_seconds, 3),
            "responses_429": self._response_statuses.get(429, 0),
        }

    async def aclose(self) -> None:
        await self._client.aclose()

    async def clob_market(self, condition_id: str) -> dict[str, Any]:
        """Return one live public CLOB market definition (read-only)."""
        if (not condition_id.startswith("0x") or len(condition_id) != 66):
            raise ValueError("invalid condition_id")
        response = await self._get(f"{config.CLOB}/markets/{condition_id}")
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise RuntimeError("malformed CLOB market response")
        return payload

    async def _get(self, url: str, params: dict[str, Any] | None = None,
                   attempts: int = 3) -> httpx.Response:
        """GET with light exponential backoff on transient failures.

        Retries network errors and 429/5xx responses so a single API blip
        doesn't skip a whole scan cycle. Returns the last response on
        exhaustion (caller decides what to do with the status code).
        """
        delay = 0.5
        last_exc: Exception | None = None
        resp: httpx.Response | None = None
        for i in range(attempts):
            try:
                await self._limiter.acquire()
                self.requests += 1
                resp = await self._client.get(url, params=params)
                self._response_statuses[resp.status_code] = (
                    self._response_statuses.get(resp.status_code, 0) + 1
                )
                if resp.status_code not in _RETRY_STATUS:
                    return resp
                if resp.status_code == 429:
                    delay = self._limiter.apply_retry_after(
                        resp.headers.get("Retry-After"), delay
                    )
                last_exc = None
            except httpx.HTTPError as e:
                last_exc = e
                resp = None
            if i < attempts - 1:
                await asyncio.sleep(delay)
                delay *= 2
        if resp is not None:
            return resp
        assert last_exc is not None
        raise last_exc

    async def _post(self, url: str, json_body: Any, attempts: int = 3) -> httpx.Response:
        """POST with the same light backoff as :meth:`_get`."""
        delay = 0.5
        last_exc: Exception | None = None
        resp: httpx.Response | None = None
        for i in range(attempts):
            try:
                await self._limiter.acquire()
                self.requests += 1
                resp = await self._client.post(url, json=json_body)
                self._response_statuses[resp.status_code] = (
                    self._response_statuses.get(resp.status_code, 0) + 1
                )
                if resp.status_code not in _RETRY_STATUS:
                    return resp
                if resp.status_code == 429:
                    delay = self._limiter.apply_retry_after(
                        resp.headers.get("Retry-After"), delay
                    )
                last_exc = None
            except httpx.HTTPError as e:
                last_exc = e
                resp = None
            if i < attempts - 1:
                await asyncio.sleep(delay)
                delay *= 2
        if resp is not None:
            return resp
        assert last_exc is not None
        raise last_exc

    async def fetch_reward_markets(self) -> list[Market]:
        """Enumerate every market currently sampled for LP rewards."""
        out: list[Market] = []
        cursor = ""
        seen_cursors: set[str] = set()
        while True:
            r = await self._get(f"{config.CLOB}/sampling-markets",
                                 params={"next_cursor": cursor})
            r.raise_for_status()
            j = r.json()
            for raw in j.get("data", []):
                m = normalize(raw)
                if m is not None:
                    out.append(m)
            cursor = j.get("next_cursor") or ""
            if not cursor or cursor == "LTE=" or cursor in seen_cursors:
                break
            seen_cursors.add(cursor)
        return out

    async def _fetch_overlay_source(self, path: str,
                                    deadline: float | None = None) -> dict[str, dict[str, Any]]:
        """Fetch one cursor-paginated rewards endpoint into ``condition_id -> record``.

        Tolerant of both ``{"data":[...]}`` and a bare list, and of a missing
        cursor (single page). Any failure yields whatever was gathered so far.
        ``deadline`` (monotonic secs) caps wall-clock time — we stop early if the
        API is slow/rate-limited rather than block the caller indefinitely.
        """
        out: dict[str, dict[str, Any]] = {}
        cursor = ""
        seen: set[str] = set()
        try:
            for _ in range(50):  # hard cap so an unexpected shape can't loop forever
                if deadline is not None and time.monotonic() > deadline:
                    break
                r = await self._get(f"{config.CLOB}{path}",
                                    params={"next_cursor": cursor} if cursor else None)
                if r.status_code != 200:
                    break
                j = r.json()
                rows = j.get("data") if isinstance(j, dict) else j
                for rec in rows or []:
                    cid = str(rec.get("condition_id") or "")
                    if cid:
                        out[cid] = rec
                cursor = (j.get("next_cursor") or "") if isinstance(j, dict) else ""
                if not cursor or cursor == "LTE=" or cursor in seen:
                    break
                seen.add(cursor)
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        return out

    async def _fetch_low_volume_overlay(self, deadline: float | None = None) -> dict[str, dict[str, Any]]:
        """Fetch ``/rewards/markets/multi`` sorted by volume ASCENDING, stopping
        once a page clears ``VOLUME_FULL_USD``.

        ``/multi`` is the FULL market list (tens of thousands, 100/page), so a
        blind full pagination is far too heavy (it blocked the cache refresh).
        But we only NEED volume for markets below the guard's full-credit
        threshold — above it the guard returns 1.0 whether the volume is known
        or not. Sorted ascending (verified param `order_by=volume_24hr` +
        `ascending=true`, 2026-07-07), the zero/low-volume markets — the guard's
        actual targets — come first, so a handful of pages covers them; once a
        page's max volume clears the threshold, every later market is above it
        too and we stop. Bounded by ``OVERLAY_MULTI_MAX_PAGES`` as a safety net.
        """
        out: dict[str, dict[str, Any]] = {}
        cursor = ""
        seen: set[str] = set()
        stop_at = config.VOLUME_FULL_USD
        try:
            for _ in range(max(1, config.OVERLAY_MULTI_MAX_PAGES)):
                if deadline is not None and time.monotonic() > deadline:
                    break
                params: dict[str, Any] = {"order_by": "volume_24hr",
                                          "ascending": "true"}
                if cursor:
                    params["next_cursor"] = cursor
                r = await self._get(f"{config.CLOB}/rewards/markets/multi",
                                    params=params)
                if r.status_code != 200:
                    break
                j = r.json()
                rows = j.get("data") if isinstance(j, dict) else j
                page_max_vol = 0.0
                for rec in rows or []:
                    cid = str(rec.get("condition_id") or "")
                    if cid:
                        out[cid] = rec
                    page_max_vol = max(page_max_vol,
                                       _safe_float(rec.get("volume_24hr")) or 0.0)
                # Ascending order → once this page's top volume clears the
                # threshold, every remaining market is above it. Nothing left
                # worth fetching (the guard gives them full credit anyway).
                if stop_at > 0 and page_max_vol >= stop_at:
                    break
                cursor = (j.get("next_cursor") or "") if isinstance(j, dict) else ""
                if not cursor or cursor == "LTE=" or cursor in seen:
                    break
                seen.add(cursor)
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        return out

    async def fetch_rewards_overlay(self) -> dict[str, dict[str, Any]]:
        """Best-effort map ``condition_id -> enrichment record`` — the reward
        fields ``/sampling-markets`` lacks. Merges TWO verified endpoints
        (shapes confirmed live 2026-07-07):

        * ``/rewards/markets/current`` — authoritative ``native_daily_rate`` /
          ``total_daily_rate`` (sponsored-aware pool), reward-only so it
          paginates to the end (~14 pages of 500).
        * ``/rewards/markets/multi`` — ``market_competitiveness`` + ``volume_24hr``,
          fetched low-volume-first with an early stop (see
          :meth:`_fetch_low_volume_overlay`) since it's the full market list.
          Merged onto the same ``condition_id`` (enrichment fields only, so it
          never clobbers the /current pool).

        On ANY failure the relevant source yields ``{}`` and the scan degrades
        to native-pool behaviour. Note ``market_competitiveness`` is therefore
        only populated for low-volume markets (fine — it's logged, not rated).
        """
        deadline = time.monotonic() + config.OVERLAY_TIME_BUDGET_SEC
        combined = await self._fetch_overlay_source(
            "/rewards/markets/current", deadline=deadline)
        low_vol = await self._fetch_low_volume_overlay(deadline=deadline)
        for cid, rec in low_vol.items():
            target = combined.setdefault(cid, {"condition_id": cid})
            for k in ("market_competitiveness", "volume_24hr", "spread"):
                if k in rec:
                    target[k] = rec[k]
        return combined

    async def event_info(self, market_slug: str) -> tuple[str, str]:
        """Return (event_title, event_slug) for a market, via the Gamma API.

        Used to build the /rewards deep-link (which searches by event title)
        and a clean /event/<event>/<market> page link. Returns ("","") on any
        failure so callers fall back gracefully.

        Results are cached for ``self._event_ttl`` seconds (event title/slug are
        effectively static), so the per-card enrich pass doesn't re-hit Gamma for
        the same market on every scan and across every user. Transient failures
        are NOT cached, so a blip is retried on the next call.
        """
        if not market_slug:
            return "", ""
        now = time.monotonic()
        hit = self._event_cache.get(market_slug)
        if hit is not None and now - hit[0] < self._event_ttl:
            return hit[1]
        try:
            r = await self._get(f"{config.GAMMA}/markets", params={"slug": market_slug})
            if r.status_code != 200:
                return "", ""
            data = r.json()
            if not data:
                result = ("", "")
            else:
                events = data[0].get("events") or []
                if not events:
                    result = ("", "")
                else:
                    ev = events[0]
                    result = (str(ev.get("title") or ""), str(ev.get("slug") or ""))
        except (httpx.HTTPError, ValueError, KeyError, IndexError):
            return "", ""
        self._event_cache[market_slug] = (now, result)
        return result

    async def get_book(self, token_id: str) -> dict[str, Any] | None:
        try:
            r = await self._get(f"{config.CLOB}/book", params={"token_id": token_id})
            if r.status_code != 200:
                return None
            return r.json()
        except httpx.HTTPError:
            return None

    async def get_books(self, token_ids: list[str]) -> dict[str, dict[str, Any] | None]:
        """Fetch many orderbooks in one batched call via ``POST /books``.

        Returns ``asset_id -> book`` (None for any token the API didn't return).
        Replaces N single ``GET /book`` round-trips with
        ``ceil(N / BOOKS_BATCH_SIZE)`` POSTs — the main network win for the
        competition pass. Chunks are fetched concurrently (bounded), and any
        failed chunk just leaves its tokens as None (treated as n/a downstream).
        """
        ids = [t for t in dict.fromkeys(token_ids) if t]  # de-dupe, drop empties
        if not ids:
            return {}
        out: dict[str, dict[str, Any] | None] = {t: None for t in ids}
        size = max(1, config.BOOKS_BATCH_SIZE)
        chunks = [ids[i:i + size] for i in range(0, len(ids), size)]
        sem = asyncio.Semaphore(config.BOOK_CONCURRENCY)

        async def one(chunk: list[str]) -> None:
            async with sem:
                try:
                    r = await self._post(f"{config.CLOB}/books",
                                         [{"token_id": t} for t in chunk])
                    if r.status_code != 200:
                        return
                    for item in r.json() or []:
                        aid = str(item.get("asset_id") or "")
                        if aid in out:
                            out[aid] = item
                except (httpx.HTTPError, ValueError):
                    return

        await asyncio.gather(*(one(c) for c in chunks))
        return out

    async def competition_in_zone(self, m: Market,
                                  book: Any = _UNSET) -> float | None:
        """Total share size resting within max_spread of the midpoint.

        Our replica of Polymarket's "Comp." column. Lower = less crowded.

        The reward zone is centred on the *live* midpoint computed from the
        book we just fetched — (best_bid + best_ask) / 2 — not on the market's
        snapshot price, which can be stale or a last-trade price and would slide
        the window off the real zone (counting the wrong levels). Falls back to
        the snapshot price only when one side of the book is empty.

        Returns None when there's no orderbook data (book fetch failed / no
        token), 0.0 when the book is fetched but nothing rests in the zone.

        ``book`` may be passed in pre-fetched (e.g. from a batched
        :meth:`get_books` call) to skip the per-market round-trip; left unset it
        fetches the single book as before.
        """
        if m.max_spread <= 0 or not m.token_id_yes:
            return None
        band = m.max_spread / 100.0  # cents -> price units
        if book is _UNSET:
            book = await self.get_book(m.token_id_yes)
        if not book:
            return None
        bids = book.get("bids") or []
        asks = book.get("asks") or []
        center = _midpoint(bids, asks, m.price)
        total = 0.0
        for levels in (bids, asks):
            for lvl in levels:
                try:
                    price = float(lvl["price"])
                    size = float(lvl["size"])
                except (KeyError, TypeError, ValueError):
                    continue
                if abs(price - center) <= band:
                    total += size
        return total

    async def zone_score(self, m: Market, book: Any = _UNSET) -> float | None:
        """Distance-weighted resting competition, in Polymarket's own reward
        units — a more realistic input for est_daily than the plain share sum
        in :meth:`competition_in_zone`.

        Polymarket's real scoring rule is quadratic in distance from the
        midpoint, not flat: an order's score is
        ``size * ((v - s) / v) ** 2`` where ``v`` = ``max_spread`` (cents) and
        ``s`` = the order's distance from the midpoint (cents) — see
        ``docs/polymarket-api-facts.md``. An order resting right at the
        midpoint scores its full size; one sitting at the very edge of the
        zone scores ~0 even though it counts fully toward the flat sum. So
        ``competition_in_zone`` (equal weight regardless of distance)
        systematically overstates how much a market's fattest-but-farthest
        resting size actually competes for the reward.

        Known limitation: the real per-maker formula also gives up to a 3x
        bonus (``c``) to a maker quoting BOTH sides, computed per-maker from
        their own matched bid+ask size. A public orderbook doesn't expose
        maker identity, so we can't reconstruct that per-maker pairing here —
        this returns the flat (un-bonused) distance-weighted sum of ALL
        resting size on both sides, which is still a materially better proxy
        than an unweighted sum, but can understate a market whose real makers
        are predominantly quoting two-sided (in which case the true total
        competing score would be higher, up to 3x, than this estimate).

        Returns None when there's no orderbook data, 0.0 when the book is
        fetched but nothing scores in the zone. ``book`` may be pre-fetched
        (e.g. from a batched :meth:`get_books` call) to skip the round-trip.
        """
        if m.max_spread <= 0 or not m.token_id_yes:
            return None
        v = m.max_spread  # cents
        if book is _UNSET:
            book = await self.get_book(m.token_id_yes)
        if not book:
            return None
        bids = book.get("bids") or []
        asks = book.get("asks") or []
        center = _midpoint(bids, asks, m.price)
        total = 0.0
        for levels in (bids, asks):
            for lvl in levels:
                try:
                    price = float(lvl["price"])
                    size = float(lvl["size"])
                except (KeyError, TypeError, ValueError):
                    continue
                s = abs(price - center) * 100.0  # price units -> cents
                if s > v:
                    continue
                weight = ((v - s) / v) ** 2
                total += size * weight
        return total
