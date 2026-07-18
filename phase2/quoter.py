"""Owner-only paper quoter and risk-manager foundation for Phase 2.

This module is intentionally read-only.  It plans the two resting BUY legs
(YES and NO), models order age/scoring, and exercises the state machine against
live public books without loading wallet credentials or posting an order.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import time
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any

import httpx

from .limits import MAX_FARM_CAPITAL_USD, MAX_FARM_SHARES

# Backward-compatible names used by the paper/live quoter and its tests.
# Values are explicit owner-pilot safety ceilings, configurable only at deploy.
DEFAULT_MAX_CAPITAL_USD = MAX_FARM_CAPITAL_USD
DEFAULT_MAX_SHARES = MAX_FARM_SHARES
DEFAULT_INTERVAL_SEC = 15.0


@dataclass(frozen=True)
class BookTop:
    bid: float
    ask: float
    adjusted_mid: float
    tick: float


@dataclass(frozen=True)
class QuoteLeg:
    outcome: str
    token_id: str
    price: float
    size: float

    @property
    def notional(self) -> float:
        return self.price * self.size


@dataclass(frozen=True)
class QuotePlan:
    condition_id: str
    legs: tuple[QuoteLeg, QuoteLeg]
    max_spread_cents: float
    min_size: float
    moas: int

    @property
    def total_notional(self) -> float:
        return sum(leg.notional for leg in self.legs)


@dataclass
class PaperState:
    plan: QuotePlan | None = None
    placed_at: float = 0.0


@dataclass(frozen=True)
class QuoterConfig:
    condition_id: str
    yes_token_id: str
    no_token_id: str
    size: float = DEFAULT_MAX_SHARES
    max_capital_usd: float = DEFAULT_MAX_CAPITAL_USD
    expected_neg_risk: bool = False
    interval_sec: float = DEFAULT_INTERVAL_SEC
    cycles: int = 1
    heartbeat_file: str = ""

    def validate(self) -> None:
        if not self.condition_id.startswith("0x") or len(self.condition_id) != 66:
            raise ValueError("condition_id must be a bytes32 hex value")
        if not self.yes_token_id.isdigit() or not self.no_token_id.isdigit():
            raise ValueError("both token IDs must be numeric")
        if self.yes_token_id == self.no_token_id:
            raise ValueError("YES and NO token IDs must differ")
        if not 0 < self.size <= DEFAULT_MAX_SHARES:
            raise ValueError(f"size must be in (0, {DEFAULT_MAX_SHARES:g}]")
        if not 0 < self.max_capital_usd <= DEFAULT_MAX_CAPITAL_USD:
            raise ValueError(
                f"capital cap must be in (0, ${DEFAULT_MAX_CAPITAL_USD:.2f}]")
        if self.interval_sec <= 0 or self.cycles < 0:
            raise ValueError("interval must be positive and cycles cannot be negative")


def _levels(raw: Any) -> list[tuple[float, float]]:
    levels: list[tuple[float, float]] = []
    for item in raw or []:
        try:
            price = float(item["price"])
            size = float(item["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if 0 < price < 1 and size > 0:
            levels.append((price, size))
    return levels


def size_cutoff_midpoint(book: dict[str, Any], cutoff: float) -> BookTop:
    """Return top of book and a midpoint that ignores sub-cutoff dust levels."""
    bids = sorted(_levels(book.get("bids")), reverse=True)
    asks = sorted(_levels(book.get("asks")))
    if not bids or not asks:
        raise RuntimeError("fail-closed: two-sided order book required")
    adjusted_bid = next((price for price, size in bids if size >= cutoff), None)
    adjusted_ask = next((price for price, size in asks if size >= cutoff), None)
    if adjusted_bid is None or adjusted_ask is None:
        raise RuntimeError("fail-closed: no size-cutoff-adjusted midpoint")
    bid, ask = bids[0][0], asks[0][0]
    if bid >= ask or adjusted_bid >= adjusted_ask:
        raise RuntimeError("fail-closed: crossed or locked book")
    tick = float(book.get("tick_size") or 0)
    if tick not in {0.1, 0.01, 0.001, 0.0001}:
        raise RuntimeError("fail-closed: unsupported tick size")
    return BookTop(bid=bid, ask=ask,
                   adjusted_mid=(adjusted_bid + adjusted_ask) / 2, tick=tick)


def _tick_aligned(price: float, tick: float) -> bool:
    value = Decimal(str(price)) / Decimal(str(tick))
    return value == value.to_integral_value()


def build_plan(config: QuoterConfig, market: dict[str, Any], compact: dict[str, Any],
               books: dict[str, dict[str, Any]]) -> tuple[QuotePlan, dict[str, BookTop]]:
    """Build a safe two-sided paper quote or fail closed."""
    if market.get("active") is not True or market.get("closed") is not False:
        raise RuntimeError("fail-closed: market is not live")
    if market.get("accepting_orders") is not True:
        raise RuntimeError("fail-closed: market is not accepting orders")
    if bool(market.get("neg_risk")) != config.expected_neg_risk:
        raise RuntimeError("fail-closed: neg_risk metadata mismatch")
    market_tokens = {str(item.get("token_id")): str(item.get("outcome", "")).upper()
                     for item in (market.get("tokens") or [])}
    if (market_tokens.get(config.yes_token_id) != "YES" or
            market_tokens.get(config.no_token_id) != "NO"):
        raise RuntimeError("fail-closed: configured tokens do not match market outcomes")
    if compact.get("c") != config.condition_id:
        raise RuntimeError("fail-closed: compact market condition mismatch")

    rewards = market.get("rewards") or {}
    min_size = float(rewards.get("min_size") or 0)
    max_spread = float(rewards.get("max_spread") or 0)
    if min_size <= 0 or max_spread <= 0 or config.size < min_size:
        raise RuntimeError("fail-closed: quote does not meet reward requirements")
    if config.size > DEFAULT_MAX_SHARES:
        raise RuntimeError("fail-closed: share cap exceeded")

    reward_compact = compact.get("r") or {}
    moas = int(reward_compact.get("moas") or 0)
    if reward_compact.get("e") is not True or moas < 0:
        raise RuntimeError("fail-closed: reward sampling is not enabled")
    if (float(reward_compact.get("mi") or 0) != min_size or
            float(reward_compact.get("ma") or 0) != max_spread):
        raise RuntimeError("fail-closed: reward metadata sources disagree")

    tops: dict[str, BookTop] = {}
    legs: list[QuoteLeg] = []
    for outcome, token_id in (("YES", config.yes_token_id),
                              ("NO", config.no_token_id)):
        book = books.get(token_id) or {}
        if bool(book.get("neg_risk")) != config.expected_neg_risk:
            raise RuntimeError("fail-closed: book routing metadata mismatch")
        top = size_cutoff_midpoint(book, min_size)
        price = top.bid
        if not _tick_aligned(price, top.tick) or price >= top.ask:
            raise RuntimeError("fail-closed: quote is not post-only/tick-aligned")
        spread_cents = abs(top.adjusted_mid - price) * 100
        if spread_cents > max_spread + 1e-9:
            raise RuntimeError("fail-closed: best bid is outside reward zone")
        tops[outcome] = top
        legs.append(QuoteLeg(outcome, token_id, price, config.size))

    plan = QuotePlan(config.condition_id, (legs[0], legs[1]), max_spread,
                     min_size, moas)
    if plan.total_notional > config.max_capital_usd + 1e-9:
        raise RuntimeError("fail-closed: total quote capital exceeds cap")
    return plan, tops


def decide_action(state: PaperState, desired: QuotePlan,
                  tops: dict[str, BookTop]) -> str:
    """Avoid churn: hold an existing quote while both legs remain reward-valid."""
    if state.plan is None:
        return "PLACE"
    if state.plan.condition_id != desired.condition_id:
        return "REPLACE"
    for leg in state.plan.legs:
        top = tops[leg.outcome]
        if leg.price >= top.ask:
            return "REPLACE"
        if abs(top.adjusted_mid - leg.price) * 100 > desired.max_spread_cents + 1e-9:
            return "REPLACE"
        if not _tick_aligned(leg.price, top.tick):
            return "REPLACE"
    return "HOLD"


class PublicQuoterAPI:
    def __init__(self, timeout: float = 10.0):
        self.client = httpx.Client(timeout=timeout, headers={"User-Agent": "lp-radar"})

    def snapshot(self, config: QuoterConfig) -> tuple[dict[str, Any], dict[str, Any],
                                                      dict[str, dict[str, Any]]]:
        host = "https://clob.polymarket.com"
        market = self.client.get(f"{host}/markets/{config.condition_id}")
        compact = self.client.get(f"{host}/clob-markets/{config.condition_id}")
        market.raise_for_status()
        compact.raise_for_status()
        books: dict[str, dict[str, Any]] = {}
        for token in (config.yes_token_id, config.no_token_id):
            response = self.client.get(f"{host}/book", params={"token_id": token})
            response.raise_for_status()
            books[token] = response.json()
        return market.json(), compact.json(), books

    def close(self) -> None:
        self.client.close()


def _write_heartbeat(path: str) -> None:
    if not path:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(str(int(time.time())), encoding="ascii")


def run_paper(config: QuoterConfig, api: PublicQuoterAPI | None = None) -> int:
    config.validate()
    api = api or PublicQuoterAPI()
    state = PaperState()
    stop = False

    def request_stop(*_args: object) -> None:
        nonlocal stop
        stop = True

    previous_sigint = signal.getsignal(signal.SIGINT)
    previous_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    cycle = 0
    try:
        while not stop and (config.cycles == 0 or cycle < config.cycles):
            cycle += 1
            market, compact, books = api.snapshot(config)
            desired, tops = build_plan(config, market, compact, books)
            action = decide_action(state, desired, tops)
            now = time.time()
            if action in {"PLACE", "REPLACE"}:
                state.plan = desired
                state.placed_at = now
            age = max(0, int(now - state.placed_at))
            event = {
                "mode": "paper",
                "cycle": cycle,
                "action": action,
                "condition_id": config.condition_id,
                "quotes": {leg.outcome: {"price": leg.price, "size": leg.size}
                           for leg in state.plan.legs},
                "capital_usd": round(state.plan.total_notional, 4),
                "age_seconds": age,
                "would_score": age >= state.plan.moas,
                "moas": state.plan.moas,
            }
            print(json.dumps(event, separators=(",", ":"), sort_keys=True))
            _write_heartbeat(config.heartbeat_file)
            if not stop and (config.cycles == 0 or cycle < config.cycles):
                time.sleep(config.interval_sec)
        return 0
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)
        api.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("paper",), default="paper")
    parser.add_argument("--condition-id", default=os.getenv("PHASE2_CONDITION_ID", ""))
    parser.add_argument("--yes-token-id", default=os.getenv("PHASE2_YES_TOKEN_ID", ""))
    parser.add_argument("--no-token-id", default=os.getenv("PHASE2_NO_TOKEN_ID", ""))
    parser.add_argument("--size", type=float,
                        default=float(os.getenv("PHASE2_QUOTE_SIZE", "20")))
    parser.add_argument("--max-capital", type=float,
                        default=float(os.getenv("PHASE2_MAX_CAPITAL_USD", "20")))
    parser.add_argument("--neg-risk", action="store_true")
    parser.add_argument("--interval", type=float,
                        default=float(os.getenv("PHASE2_QUOTE_INTERVAL_SEC", "15")))
    parser.add_argument("--cycles", type=int, default=1,
                        help="0 runs until SIGINT/SIGTERM; default is one safe cycle")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    config = QuoterConfig(
        condition_id=args.condition_id,
        yes_token_id=args.yes_token_id,
        no_token_id=args.no_token_id,
        size=args.size,
        max_capital_usd=args.max_capital,
        expected_neg_risk=args.neg_risk,
        interval_sec=args.interval,
        cycles=args.cycles,
        heartbeat_file=os.getenv("PHASE2_QUOTER_HEARTBEAT_FILE", ""),
    )
    return run_paper(config)


if __name__ == "__main__":
    raise SystemExit(main())
