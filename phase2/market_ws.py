"""Read-only Polymarket Market WebSocket monitor for the paper quoter."""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .quoter import PublicQuoterAPI, QuotePlan, QuoterConfig, build_plan


MARKET_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
PING_INTERVAL_SEC = 10.0
PONG_TIMEOUT_SEC = 25.0


@dataclass(frozen=True)
class MarketEvent:
    kind: str
    condition_id: str
    token_id: str = ""
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class PaperStreamState:
    action: str = "HOLD"
    possible_fills: set[str] = field(default_factory=set)
    tick_changes: int = 0
    resolved: bool = False
    events: int = 0
    pongs: int = 0
    reconnects: int = 0


def subscription_message(token_ids: tuple[str, str]) -> str:
    return json.dumps({
        "assets_ids": list(token_ids),
        "type": "market",
        "custom_feature_enabled": True,
    }, separators=(",", ":"), sort_keys=True)


def parse_market_message(raw: str, condition_id: str,
                         token_ids: set[str]) -> list[MarketEvent]:
    """Parse and scope one wire message; malformed/foreign data is ignored."""
    if raw == "PONG":
        return [MarketEvent("pong", condition_id)]
    try:
        decoded = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    items = decoded if isinstance(decoded, list) else [decoded]
    events: list[MarketEvent] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("event_type") or item.get("type") or "")
        market = str(item.get("market") or item.get("condition_id") or "")
        if market and market != condition_id:
            continue
        if kind == "price_change":
            changes = [change for change in (item.get("price_changes") or [])
                       if str(change.get("asset_id") or "") in token_ids]
            if changes:
                payload = dict(item)
                payload["price_changes"] = changes
                events.append(MarketEvent(kind, condition_id, payload=payload))
            continue
        token = str(item.get("asset_id") or "")
        if token and token not in token_ids:
            continue
        if kind == "market_resolved":
            assets = {str(value) for value in (item.get("assets_ids") or [])}
            if assets and not assets.intersection(token_ids):
                continue
        if kind:
            events.append(MarketEvent(kind, condition_id, token, dict(item)))
    return events


def _float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def apply_paper_event(state: PaperStreamState, plan: QuotePlan,
                      event: MarketEvent) -> str:
    """Apply conservative paper risk reactions; never claims a confirmed fill."""
    legs = {leg.token_id: leg for leg in plan.legs}
    if event.kind == "market_resolved":
        state.resolved = True
        state.action = "KILL_RESOLVED"
        return state.action
    if event.kind == "tick_size_change" and event.token_id in legs:
        state.tick_changes += 1
        state.action = "KILL_REPRICE"
        return state.action

    possible: set[str] = set()
    if event.kind == "last_trade_price" and event.token_id in legs:
        price = _float(event.payload.get("price"))
        if price is not None and price <= legs[event.token_id].price:
            possible.add(event.token_id)
    elif event.kind in {"best_bid_ask", "book"} and event.token_id in legs:
        if event.kind == "book":
            asks = [_float(item.get("price")) for item in event.payload.get("asks") or []]
            asks = [price for price in asks if price is not None]
            best_ask = min(asks) if asks else None
        else:
            best_ask = _float(event.payload.get("best_ask"))
        if best_ask is not None and best_ask <= legs[event.token_id].price:
            possible.add(event.token_id)
    elif event.kind == "price_change":
        for change in event.payload.get("price_changes") or []:
            token = str(change.get("asset_id") or "")
            best_ask = _float(change.get("best_ask"))
            if token in legs and best_ask is not None and best_ask <= legs[token].price:
                possible.add(token)

    if possible:
        state.possible_fills.update(possible)
        state.action = "PULL_POSSIBLE_FILL"
    return state.action


EventHandler = Callable[[MarketEvent], Awaitable[None]]


class MarketWSClient:
    def __init__(self, url: str = MARKET_WS_URL,
                 ping_interval: float = PING_INTERVAL_SEC,
                 pong_timeout: float = PONG_TIMEOUT_SEC):
        self.url = url
        self.ping_interval = ping_interval
        self.pong_timeout = pong_timeout

    async def run(self, condition_id: str, token_ids: tuple[str, str],
                  handler: EventHandler, stop: asyncio.Event,
                  ready: asyncio.Event | None = None) -> None:
        from websockets.asyncio.client import connect

        delay = 1.0
        while not stop.is_set():
            try:
                async with connect(self.url, ping_interval=None,
                                   open_timeout=10, close_timeout=5) as socket:
                    await socket.send(subscription_message(token_ids))
                    if ready is not None:
                        ready.set()
                    delay = 1.0
                    await self._consume(socket, condition_id, set(token_ids), handler, stop)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if stop.is_set():
                    break
                await handler(MarketEvent("reconnect", condition_id,
                                          payload={"error": type(exc).__name__,
                                                   "delay": delay}))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                delay = min(delay * 2, 30.0)

    async def _consume(self, socket: Any, condition_id: str, token_ids: set[str],
                       handler: EventHandler, stop: asyncio.Event) -> None:
        last_pong = time.monotonic()

        async def ping_loop() -> None:
            nonlocal last_pong
            while not stop.is_set():
                await socket.send("PING")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.ping_interval)
                except asyncio.TimeoutError:
                    pass
                if time.monotonic() - last_pong > self.pong_timeout:
                    await socket.close(code=1011, reason="PONG timeout")
                    return

        ping_task = asyncio.create_task(ping_loop(), name="market-ws-ping")
        try:
            while not stop.is_set():
                try:
                    raw = await asyncio.wait_for(socket.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                if raw == "PONG":
                    last_pong = time.monotonic()
                for event in parse_market_message(raw, condition_id, token_ids):
                    await handler(event)
        finally:
            ping_task.cancel()
            await asyncio.gather(ping_task, return_exceptions=True)


async def monitor_paper(config: QuoterConfig, seconds: float,
                        ws_client: MarketWSClient | None = None) -> PaperStreamState:
    """Build one public quote plan, then stress it with live public WS events."""
    config.validate()
    api = PublicQuoterAPI()
    try:
        market, compact, books = api.snapshot(config)
        plan, _ = build_plan(config, market, compact, books)
    finally:
        api.close()

    state = PaperStreamState()
    stop = asyncio.Event()
    ws_client = ws_client or MarketWSClient()

    async def handler(event: MarketEvent) -> None:
        state.events += 1
        if event.kind == "pong":
            state.pongs += 1
        elif event.kind == "reconnect":
            state.reconnects += 1
        action_before = state.action
        action = apply_paper_event(state, plan, event)
        if event.kind not in {"pong", "book", "price_change", "best_bid_ask"} or action != action_before:
            output = {"mode": "paper_ws", "event": event.kind, "action": action,
                      "possible_fills": len(state.possible_fills)}
            print(json.dumps(output, separators=(",", ":"), sort_keys=True))
        if action.startswith("KILL_") or action == "PULL_POSSIBLE_FILL":
            stop.set()

    async def timer() -> None:
        await asyncio.sleep(seconds)
        stop.set()

    timer_task = asyncio.create_task(timer(), name="paper-ws-timer")
    try:
        await ws_client.run(config.condition_id,
                            (config.yes_token_id, config.no_token_id), handler, stop)
    finally:
        stop.set()
        timer_task.cancel()
        await asyncio.gather(timer_task, return_exceptions=True)
    return state


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--condition-id", required=True)
    parser.add_argument("--yes-token-id", required=True)
    parser.add_argument("--no-token-id", required=True)
    parser.add_argument("--size", type=float, default=20)
    parser.add_argument("--max-capital", type=float, default=20)
    parser.add_argument("--neg-risk", action="store_true")
    parser.add_argument("--seconds", type=float, default=30)
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.seconds <= 0:
        raise ValueError("seconds must be positive")
    config = QuoterConfig(args.condition_id, args.yes_token_id, args.no_token_id,
                          args.size, args.max_capital, args.neg_risk)
    state = asyncio.run(monitor_paper(config, args.seconds))
    print(json.dumps({"mode": "paper_ws_summary", "action": state.action,
                      "possible_fills": len(state.possible_fills),
                      "tick_changes": state.tick_changes,
                      "resolved": state.resolved, "events": state.events,
                      "pongs": state.pongs, "reconnects": state.reconnects},
                     separators=(",", ":"),
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
