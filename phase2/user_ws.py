"""Authenticated read-only User WebSocket and inventory risk state for Phase 2."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .market_ws import PING_INTERVAL_SEC, PONG_TIMEOUT_SEC
from .reconcile import ReconciliationSnapshot


USER_WS_URL = "wss://ws-subscriptions-clob.polymarket.com/ws/user"
TERMINAL_TRADE_STATUSES = {"CONFIRMED", "FAILED"}


@dataclass(frozen=True)
class UserCredentials:
    api_key: str
    secret: str
    passphrase: str

    @classmethod
    def from_env(cls) -> "UserCredentials":
        return cls(os.getenv("PHASE2_CLOB_API_KEY", ""),
                   os.getenv("PHASE2_CLOB_SECRET", ""),
                   os.getenv("PHASE2_CLOB_PASSPHRASE", ""))

    def validate(self) -> None:
        if not self.api_key or not self.secret or not self.passphrase:
            raise ValueError("missing Phase 2 CLOB credentials")


@dataclass(frozen=True)
class UserEvent:
    kind: str
    condition_id: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class OrderRecord:
    order_id: str
    condition_id: str
    token_id: str
    outcome: str
    side: str
    price: float
    original_size: float
    size_matched: float
    event_type: str
    status: str


@dataclass(frozen=True)
class FillRecord:
    trade_id: str
    order_id: str
    condition_id: str
    token_id: str
    outcome: str
    side: str
    size: float
    price: float


@dataclass
class FillStreak:
    direction: str = ""
    timestamps: list[float] = field(default_factory=list)
    cooldown_until: float = 0.0


@dataclass(frozen=True)
class UserRiskLimits:
    max_abs_shares_per_token: float = 20.0
    max_net_cost_usd: float = 20.0
    streak_limit: int = 3
    streak_window_sec: float = 600.0
    cooldown_sec: float = 900.0


@dataclass
class UserRiskState:
    orders: dict[str, OrderRecord] = field(default_factory=dict)
    pending_fills: dict[str, tuple[FillRecord, ...]] = field(default_factory=dict)
    applied_trades: set[str] = field(default_factory=set)
    fills_by_trade: dict[str, tuple[FillRecord, ...]] = field(default_factory=dict)
    shares_by_token: dict[str, float] = field(default_factory=dict)
    cost_by_token: dict[str, float] = field(default_factory=dict)
    net_cost_usd: float = 0.0
    streaks: dict[str, FillStreak] = field(default_factory=dict)
    action: str = "HOLD"
    events: int = 0
    orders_seen: int = 0
    trades_seen: int = 0
    confirmed_fills: int = 0
    pongs: int = 0
    reconnects: int = 0
    reconciliations: int = 0
    last_reconciled_at: float = 0.0


def _set_action(state: UserRiskState, action: str) -> str:
    """Kill states are sticky until an explicit process-level reset."""
    if state.action.startswith("KILL_"):
        return state.action
    state.action = action
    return state.action


def subscription_message(credentials: UserCredentials,
                         condition_ids: tuple[str, ...]) -> str:
    credentials.validate()
    if not condition_ids:
        raise ValueError("at least one condition ID is required")
    return json.dumps({
        "auth": {"apiKey": credentials.api_key, "secret": credentials.secret,
                 "passphrase": credentials.passphrase},
        "markets": list(condition_ids),
        "type": "user",
    }, separators=(",", ":"), sort_keys=True)


def parse_user_message(raw: str, condition_ids: set[str]) -> list[UserEvent]:
    if raw == "PONG":
        return [UserEvent("pong", "")]
    try:
        decoded = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return []
    items = decoded if isinstance(decoded, list) else [decoded]
    events: list[UserEvent] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        kind = str(item.get("event_type") or "").lower()
        condition = str(item.get("market") or "")
        if kind not in {"order", "trade"}:
            continue
        if condition not in condition_ids:
            continue
        events.append(UserEvent(kind, condition, dict(item)))
    return events


def _number(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _trade_status(value: Any) -> str:
    status = str(value or "").upper()
    return status.removeprefix("TRADE_STATUS_")


def _order_record(event: UserEvent) -> OrderRecord:
    payload = event.payload
    order_id = str(payload.get("id") or "")
    token = str(payload.get("asset_id") or "")
    if not order_id or not token:
        raise RuntimeError("fail-closed: malformed order event")
    return OrderRecord(
        order_id=order_id,
        condition_id=event.condition_id,
        token_id=token,
        outcome=str(payload.get("outcome") or "").upper(),
        side=str(payload.get("side") or "").upper(),
        price=_number(payload.get("price")),
        original_size=_number(payload.get("original_size")),
        size_matched=_number(payload.get("size_matched")),
        event_type=str(payload.get("type") or "").upper(),
        status=str(payload.get("status") or "").upper(),
    )


def _fill_records(event: UserEvent, state: UserRiskState) -> tuple[FillRecord, ...]:
    payload = event.payload
    trade_id = str(payload.get("id") or "")
    if not trade_id:
        raise RuntimeError("fail-closed: trade event has no ID")
    fills: list[FillRecord] = []
    for maker in payload.get("maker_orders") or []:
        order_id = str(maker.get("order_id") or "")
        order = state.orders.get(order_id)
        if order is None:
            continue
        fills.append(FillRecord(
            trade_id, order_id, event.condition_id,
            str(maker.get("asset_id") or order.token_id),
            str(maker.get("outcome") or order.outcome).upper(),
            str(maker.get("side") or order.side).upper(),
            _number(maker.get("matched_amount")),
            _number(maker.get("price") or order.price),
        ))
    if fills:
        return tuple(fills)

    if str(payload.get("trader_side") or "").upper() == "TAKER":
        order_id = str(payload.get("taker_order_id") or "")
        return (FillRecord(
            trade_id, order_id, event.condition_id,
            str(payload.get("asset_id") or ""),
            str(payload.get("outcome") or "").upper(),
            str(payload.get("side") or "").upper(),
            _number(payload.get("size")), _number(payload.get("price")),
        ),)
    raise RuntimeError("fail-closed: maker trade cannot be attributed to a known order")


def _update_streak(state: UserRiskState, fill: FillRecord, limits: UserRiskLimits,
                   now: float) -> bool:
    streak = state.streaks.setdefault(fill.condition_id, FillStreak())
    direction = f"{fill.token_id}:{fill.side}"
    if streak.direction != direction:
        streak.direction = direction
        streak.timestamps = []
    cutoff = now - limits.streak_window_sec
    streak.timestamps = [stamp for stamp in streak.timestamps if stamp >= cutoff]
    streak.timestamps.append(now)
    if len(streak.timestamps) >= limits.streak_limit:
        streak.cooldown_until = now + limits.cooldown_sec
        return True
    return False


def _apply_confirmed_fill(state: UserRiskState, fill: FillRecord,
                          limits: UserRiskLimits, now: float) -> str:
    signed_size = fill.size if fill.side == "BUY" else -fill.size
    state.shares_by_token[fill.token_id] = (
        state.shares_by_token.get(fill.token_id, 0.0) + signed_size)
    signed_cost = fill.size * fill.price if fill.side == "BUY" else -fill.size * fill.price
    state.cost_by_token[fill.token_id] = (
        state.cost_by_token.get(fill.token_id, 0.0) + signed_cost)
    state.net_cost_usd += signed_cost
    state.confirmed_fills += 1
    cooldown = _update_streak(state, fill, limits, now)
    if cooldown:
        return _set_action(state, "KILL_FILL_STREAK_COOLDOWN")
    elif (abs(state.shares_by_token[fill.token_id]) > limits.max_abs_shares_per_token + 1e-9
          or state.net_cost_usd > limits.max_net_cost_usd + 1e-9):
        return _set_action(state, "KILL_INVENTORY_LIMIT")
    return _set_action(state, "PULL_CONFIRMED_FILL")


def apply_user_event(state: UserRiskState, event: UserEvent,
                     limits: UserRiskLimits | None = None,
                     now: float | None = None) -> str:
    limits = limits or UserRiskLimits()
    now = time.time() if now is None else now
    state.events += 1
    if event.kind == "pong":
        state.pongs += 1
        return state.action
    if event.kind == "reconnect":
        state.reconnects += 1
        return state.action
    if event.kind == "order":
        state.orders_seen += 1
        order = _order_record(event)
        state.orders[order.order_id] = order
        if order.event_type == "CANCELLATION":
            return _set_action(state, "ORDER_CANCELLED")
        elif order.size_matched > 0:
            return _set_action(state, "PULL_ORDER_PARTIAL_FILL")
        return state.action
    if event.kind != "trade":
        return state.action

    state.trades_seen += 1
    trade_id = str(event.payload.get("id") or "")
    status = _trade_status(event.payload.get("status"))
    if not trade_id or status not in {"MATCHED", "MINED", "RETRYING",
                                      "CONFIRMED", "FAILED"}:
        raise RuntimeError("fail-closed: malformed trade lifecycle event")
    if status == "FAILED":
        state.pending_fills.pop(trade_id, None)
        return _set_action(state, "TRADE_FAILED")
    if trade_id in state.applied_trades:
        return state.action
    fills = state.pending_fills.get(trade_id)
    if fills is None:
        fills = _fill_records(event, state)
        state.pending_fills[trade_id] = fills
        state.fills_by_trade[trade_id] = fills
    if status != "CONFIRMED":
        return _set_action(state, "PULL_FILL_PENDING")

    state.pending_fills.pop(trade_id, None)
    state.applied_trades.add(trade_id)
    for fill in fills:
        _apply_confirmed_fill(state, fill, limits, now)
    return state.action


def apply_reconciliation(state: UserRiskState, snapshot: ReconciliationSnapshot,
                         limits: UserRiskLimits | None = None) -> str:
    """Replace inventory from REST and refuse ambiguous in-flight CLOB state."""
    limits = limits or UserRiskLimits()
    allowed = set(snapshot.condition_ids)
    if not allowed:
        raise RuntimeError("fail-closed: empty reconciliation scope")

    for collection, scope_field in ((snapshot.orders, "market"),
                              (snapshot.trades, "market"),
                              (snapshot.positions, "conditionId")):
        if any(str(row.get(scope_field) or "") not in allowed for row in collection):
            raise RuntimeError("fail-closed: reconciliation escaped market scope")

    pending = [row for row in snapshot.trades
               if _trade_status(row.get("status")) not in TERMINAL_TRADE_STATUSES]
    state.reconciliations += 1
    state.last_reconciled_at = snapshot.fetched_at

    shares: dict[str, float] = {}
    costs: dict[str, float] = {}
    net_cost = 0.0
    for position in snapshot.positions:
        token = str(position.get("asset") or "")
        if not token:
            raise RuntimeError("fail-closed: position has no asset ID")
        size = _number(position.get("size"))
        initial_value = _number(position.get("initialValue"))
        if size < -1e-9 or initial_value < -1e-9:
            raise RuntimeError("fail-closed: malformed position values")
        shares[token] = shares.get(token, 0.0) + size
        costs[token] = costs.get(token, 0.0) + initial_value
        net_cost += initial_value
    state.shares_by_token = shares
    state.cost_by_token = costs
    state.net_cost_usd = net_cost

    for trade in snapshot.trades:
        if _trade_status(trade.get("status")) == "CONFIRMED":
            state.applied_trades.add(str(trade.get("id")))

    if snapshot.orders:
        return _set_action(state, "KILL_RECONCILED_OPEN_ORDERS")
    if pending:
        return _set_action(state, "KILL_RECONCILED_PENDING_TRADES")
    if (any(abs(value) > limits.max_abs_shares_per_token + 1e-9
            for value in shares.values())
            or net_cost > limits.max_net_cost_usd + 1e-9):
        return _set_action(state, "KILL_INVENTORY_LIMIT")
    if any(abs(value) > 1e-9 for value in shares.values()):
        return _set_action(state, "PULL_RECONCILED_POSITION")
    return _set_action(state, "HOLD")


EventHandler = Callable[[UserEvent], Awaitable[None]]
ReconcileHandler = Callable[[], Awaitable[None]]


class UserWSClient:
    def __init__(self, url: str = USER_WS_URL,
                 ping_interval: float = PING_INTERVAL_SEC,
                 pong_timeout: float = PONG_TIMEOUT_SEC):
        self.url = url
        self.ping_interval = ping_interval
        self.pong_timeout = pong_timeout

    async def run(self, credentials: UserCredentials, condition_ids: tuple[str, ...],
                  handler: EventHandler, stop: asyncio.Event,
                  reconcile: ReconcileHandler | None = None,
                  ready: asyncio.Event | None = None) -> None:
        from websockets.asyncio.client import connect

        credentials.validate()
        delay = 1.0
        while not stop.is_set():
            try:
                async with connect(self.url, ping_interval=None,
                                   open_timeout=10, close_timeout=5) as socket:
                    await socket.send(subscription_message(credentials, condition_ids))
                    if ready is not None:
                        ready.set()
                    if reconcile is not None:
                        await reconcile()
                    if stop.is_set():
                        break
                    delay = 1.0
                    await self._consume(socket, set(condition_ids), handler, stop)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if stop.is_set():
                    break
                await handler(UserEvent("reconnect", "",
                                        {"error": type(exc).__name__, "delay": delay}))
                try:
                    await asyncio.wait_for(stop.wait(), timeout=delay)
                except asyncio.TimeoutError:
                    pass
                delay = min(delay * 2, 30.0)

    async def _consume(self, socket: Any, conditions: set[str], handler: EventHandler,
                       stop: asyncio.Event) -> None:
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

        ping_task = asyncio.create_task(ping_loop(), name="user-ws-ping")
        try:
            while not stop.is_set():
                try:
                    raw = await asyncio.wait_for(socket.recv(), timeout=1.0)
                except asyncio.TimeoutError:
                    continue
                if raw == "PONG":
                    last_pong = time.monotonic()
                for event in parse_user_message(raw, conditions):
                    await handler(event)
        finally:
            ping_task.cancel()
            await asyncio.gather(ping_task, return_exceptions=True)


async def monitor_user(credentials: UserCredentials, condition_ids: tuple[str, ...],
                       seconds: float, client: UserWSClient | None = None,
                       reconciler: Any | None = None,
                       store: Any | None = None,
                       recovery: Any | None = None,
                       stable_snapshot_delay: float = 1.0) -> UserRiskState:
    credentials.validate()
    if seconds <= 0:
        raise ValueError("seconds must be positive")
    state = UserRiskState()
    stop = asyncio.Event()
    client = client or UserWSClient()

    if store is not None:
        try:
            await asyncio.to_thread(store.hydrate_state, state, condition_ids)
        except Exception as exc:
            state.action = "KILL_PERSISTENCE_FAILED"
            print(json.dumps({"mode": "user_ws", "event": "hydrate",
                              "action": state.action,
                              "error": type(exc).__name__},
                             separators=(",", ":"), sort_keys=True))
            return state

    async def handler(event: UserEvent) -> None:
        before = state.action
        try:
            action = apply_user_event(state, event)
        except RuntimeError as exc:
            state.action = "KILL_UNATTRIBUTED_EVENT"
            action = state.action
            print(json.dumps({"mode": "user_ws", "event": event.kind,
                              "action": action, "error": type(exc).__name__},
                             separators=(",", ":"), sort_keys=True))
            stop.set()
            return
        if store is not None and event.kind in {"order", "trade"}:
            try:
                await asyncio.to_thread(store.record_event, event, state)
            except Exception as exc:
                state.action = "KILL_PERSISTENCE_FAILED"
                print(json.dumps({"mode": "user_ws", "event": "persistence",
                                  "action": state.action,
                                  "error": type(exc).__name__},
                                 separators=(",", ":"), sort_keys=True))
                stop.set()
                return
            if (event.kind == "trade"
                    and _trade_status(event.payload.get("status"))
                    in TERMINAL_TRADE_STATUSES):
                state.fills_by_trade.pop(str(event.payload.get("id") or ""), None)
        if event.kind not in {"pong"} or action != before:
            print(json.dumps({"mode": "user_ws", "event": event.kind,
                              "action": action, "confirmed_fills": state.confirmed_fills},
                             separators=(",", ":"), sort_keys=True))
        if action.startswith("KILL_"):
            stop.set()

    async def timer() -> None:
        await asyncio.sleep(seconds)
        stop.set()

    async def reconcile() -> None:
        if reconciler is None:
            return
        if recovery is not None:
            try:
                result = await recovery.run(state, condition_ids)
            except Exception as exc:
                state.action = "KILL_RECOVERY_FAILED"
                print(json.dumps({"mode": "user_ws", "event": "recovery",
                                  "action": state.action,
                                  "error": type(exc).__name__},
                                 separators=(",", ":"), sort_keys=True))
                stop.set()
                return
            print(json.dumps({
                "mode": "user_ws", "event": "recovery",
                "action": result.action, "safe_resume": result.safe_resume,
                "snapshots": result.snapshots,
                "cancel_attempts": result.cancel_attempts,
                "canceled_requested": result.canceled_requested,
            }, separators=(",", ":"), sort_keys=True))
            if not result.safe_resume:
                stop.set()
            return
        attempts = 2 if store is not None else 1
        safe_resume = store is None
        try:
            for attempt in range(attempts):
                snapshot = await reconciler.fetch()
                action = apply_reconciliation(state, snapshot)
                if store is not None:
                    from .reconcile import snapshot_fingerprint
                    safe_resume = await asyncio.to_thread(
                        store.record_reconciliation, snapshot, state, action,
                        snapshot_fingerprint(snapshot))
                if action.startswith("KILL_"):
                    break
                if attempt + 1 < attempts:
                    await asyncio.sleep(stable_snapshot_delay)
        except Exception as exc:
            state.action = "KILL_RECONCILIATION_FAILED"
            print(json.dumps({"mode": "user_ws", "event": "reconciliation",
                              "action": state.action,
                              "error": type(exc).__name__},
                             separators=(",", ":"), sort_keys=True))
            stop.set()
            return
        if store is not None and not action.startswith("KILL_") and not safe_resume:
            state.action = "KILL_RECONCILIATION_UNSTABLE"
            action = state.action
        print(json.dumps({"mode": "user_ws", "event": "reconciliation",
                          "action": action, "orders": len(snapshot.orders),
                          "trades": len(snapshot.trades),
                          "positions": len(snapshot.positions)},
                         separators=(",", ":"), sort_keys=True))
        if action.startswith("KILL_"):
            stop.set()

    timer_task = asyncio.create_task(timer(), name="user-ws-timer")
    try:
        await client.run(credentials, condition_ids, handler, stop, reconcile)
    finally:
        stop.set()
        timer_task.cancel()
        await asyncio.gather(timer_task, return_exceptions=True)
    return state


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--condition-id", action="append", required=True)
    parser.add_argument("--seconds", type=float, default=30)
    parser.add_argument("--database-url", default=os.getenv("PHASE2_DATABASE_URL", ""))
    parser.add_argument(
        "--recovery-timeout", type=float,
        default=float(os.getenv("PHASE2_RECOVERY_TIMEOUT_SEC", "60")))
    return parser


def main() -> int:
    args = build_parser().parse_args()
    credentials = UserCredentials.from_env()
    condition_ids = tuple(args.condition_id)
    from .reconcile import RestReconciler
    reconciler = RestReconciler.from_env(credentials, condition_ids)
    from .store import Phase2Store
    store = Phase2Store(args.database_url)
    store.create_schema()
    from .recovery import (RECOVERY_CANCEL_CONFIRMATION, ClobCancellationAdapter,
                           RecoveryController, RecoveryPolicy)
    cancel_enabled = (os.getenv("PHASE2_RECOVERY_CANCEL_CONFIRMATION", "")
                      == RECOVERY_CANCEL_CONFIRMATION)
    canceller = ClobCancellationAdapter(reconciler.client) if cancel_enabled else None
    recovery = RecoveryController(
        reconciler, store, canceller,
        RecoveryPolicy(timeout_sec=args.recovery_timeout),
    )
    state = asyncio.run(monitor_user(credentials, condition_ids, args.seconds,
                                     reconciler=reconciler, store=store,
                                     recovery=recovery))
    summary = {
        "mode": "user_ws_summary", "action": state.action,
        "events": state.events, "orders": state.orders_seen,
        "trades": state.trades_seen, "confirmed_fills": state.confirmed_fills,
        "pongs": state.pongs, "reconnects": state.reconnects,
        "reconciliations": state.reconciliations,
        "inventory_tokens": len([value for value in state.shares_by_token.values()
                                 if abs(value) > 1e-9]),
    }
    print(json.dumps(summary, separators=(",", ":"), sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
