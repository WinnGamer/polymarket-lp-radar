"""Crash-safe, owner-only single-market quote cycle for Phase 2.

Paper mode remains the default.  Armed mode is deliberately finite: recover,
connect both streams, establish REST heartbeat, sign and pre-register two GTC
orders, batch-post them post-only, hold briefly, cancel, and recover again.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
from dataclasses import dataclass
from typing import Any

from .market_ws import MarketEvent, MarketWSClient, PaperStreamState, apply_paper_event
from .limits import MAX_FARM_CAPITAL_USD, MAX_FARM_SHARES
from .owner_spike import LIVE_CONFIRMATION, OwnerSpikeConfig, _client, assert_geoblock_allowed
from .quoter import (PaperState, PublicQuoterAPI, QuoteLeg, QuotePlan, QuoterConfig,
                     build_plan, decide_action)
from .reconcile import RestReconciler
from .recovery import ClobCancellationAdapter, RecoveryController, RecoveryPolicy
from .store import Phase2Store
from .user_ws import (TERMINAL_TRADE_STATUSES, UserCredentials, UserEvent,
                      UserRiskState, UserWSClient, _fill_records, _trade_status,
                      apply_user_event)


AUTOMATION_CONFIRMATION = "I_ACCEPT_AUTOMATED_QUOTING"


class _OperatorStop(Exception):
    """Internal control flow: stop before posting without converting to KILL."""


def _safe_exception_label(exc: Exception) -> str:
    """Return a diagnostic that cannot contain signing or request material."""
    response = getattr(exc, "response", None)
    status_code = getattr(response, "status_code", None)
    if isinstance(status_code, int) and 100 <= status_code <= 599:
        return f"HTTP_{status_code}"
    return type(exc).__name__


def assert_no_preexisting_open_orders(client: Any) -> None:
    """Keep the account-wide heartbeat from taking ownership of manual orders."""
    orders = client.get_open_orders()
    if not isinstance(orders, list):
        raise RuntimeError("fail-closed: malformed open-orders response")
    if any(not isinstance(order, dict) for order in orders):
        raise RuntimeError("fail-closed: malformed open order")
    if orders:
        raise RuntimeError(
            "fail-closed: auto-farm requires zero pre-existing open orders "
            "because the CLOB heartbeat dead-man switch is account-wide")


@dataclass(frozen=True)
class CycleResult:
    action: str
    posted: int
    canceled_requested: int
    safe_cleanup: bool
    scoring: int = 0
    inventory_state: str = ""


@dataclass(frozen=True)
class SessionResult:
    action: str
    cycles: int
    posted: int
    canceled_requested: int
    scoring_checks_passed: int
    safe_cleanup: bool
    inventory_state: str = ""


@dataclass(frozen=True)
class InventoryGateResult:
    action: str
    safe_cleanup: bool
    snapshots: int
    inventory_state: str
    merged: bool = False


class PublicPlanSource:
    """Fresh public plan snapshots used by the live reprice guard."""

    def __init__(self, config: QuoterConfig, api: PublicQuoterAPI | None = None):
        self.config = config
        self.api = api or PublicQuoterAPI()

    def _snapshot(self) -> tuple[QuotePlan, dict[str, Any]]:
        market, compact, books = self.api.snapshot(self.config)
        return build_plan(self.config, market, compact, books)

    def snapshot(self) -> tuple[QuotePlan, dict[str, float]]:
        plan, tops = self._snapshot()
        return plan, {name: top.tick for name, top in tops.items()}

    def quote_still_valid(self, resting: QuotePlan) -> bool:
        try:
            desired, tops = self._snapshot()
        except RuntimeError:
            return False
        return decide_action(PaperState(plan=resting), desired, tops) == "HOLD"

    def close(self) -> None:
        self.api.close()


def signed_order_hash(client: Any, signed_order: Any, neg_risk: bool) -> str:
    """Return the V2 EIP-712 order hash used by CLOB as ``orderID``."""
    from py_clob_client_v2.config import get_contract_config
    from py_clob_client_v2.order_utils import ExchangeOrderBuilderV2

    config = get_contract_config(client.builder.signer.get_chain_id())
    exchange = config.neg_risk_exchange_v2 if neg_risk else config.exchange_v2
    builder = ExchangeOrderBuilderV2(
        exchange, client.builder.signer.get_chain_id(), client.builder.signer)
    return builder.build_order_hash(builder.build_order_typed_data(signed_order))


class LiveOrderGateway:
    """Narrow signing/posting surface; cancellation remains a separate adapter."""

    def __init__(self, client: Any, *, neg_risk: bool):
        self.client = client
        self.neg_risk = neg_risk

    def prepare(self, plan: QuotePlan, ticks: dict[str, float]) -> tuple[dict[str, Any], ...]:
        from py_clob_client_v2.clob_types import OrderArgsV2, PartialCreateOrderOptions
        from py_clob_client_v2.order_builder.constants import BUY

        result: list[dict[str, Any]] = []
        for leg in plan.legs:
            tick = str(ticks[leg.outcome])
            signed = self.client.create_order(
                OrderArgsV2(token_id=leg.token_id, price=leg.price,
                            size=leg.size, side=BUY),
                PartialCreateOrderOptions(tick_size=tick, neg_risk=self.neg_risk),
            )
            result.append({
                "order_id": signed_order_hash(self.client, signed, self.neg_risk),
                "token_id": leg.token_id, "outcome": leg.outcome,
                "side": "BUY", "price": leg.price, "size": leg.size,
                "signed": signed,
            })
        return tuple(result)

    def post(self, prepared: tuple[dict[str, Any], ...]) -> tuple[dict[str, Any], ...]:
        from py_clob_client_v2.clob_types import OrderType, PostOrdersV2Args

        response = self.client.post_orders([
            PostOrdersV2Args(order=item["signed"], orderType=OrderType.GTC)
            for item in prepared
        ], post_only=True)
        if not isinstance(response, list) or len(response) != len(prepared):
            raise RuntimeError("fail-closed: malformed batch-post response")
        return tuple(response)

    def prepare_break_even_exit(self, fills: tuple[Any, ...],
                                ticks: dict[str, float]) -> tuple[dict[str, Any], ...]:
        """Create post-only SELL intents at each confirmed buy's exact price."""
        from py_clob_client_v2.clob_types import OrderArgsV2, PartialCreateOrderOptions
        from py_clob_client_v2.order_builder.constants import SELL

        prepared: list[dict[str, Any]] = []
        for fill in fills:
            if fill.side != "BUY" or fill.size <= 0 or not 0 < fill.price < 1:
                raise RuntimeError("fail-closed: invalid confirmed buy fill for exit")
            tick = str(ticks.get(fill.outcome) or "")
            if not tick:
                raise RuntimeError("fail-closed: missing tick for break-even exit")
            signed = self.client.create_order(
                OrderArgsV2(token_id=fill.token_id, price=fill.price,
                            size=fill.size, side=SELL),
                PartialCreateOrderOptions(tick_size=tick, neg_risk=self.neg_risk),
            )
            prepared.append({
                "order_id": signed_order_hash(self.client, signed, self.neg_risk),
                "token_id": fill.token_id, "outcome": fill.outcome,
                "side": "SELL", "price": fill.price, "size": fill.size,
                "signed": signed,
            })
        if not prepared:
            raise RuntimeError("fail-closed: no confirmed buy fills for exit")
        return tuple(prepared)

    def scoring(self, order_ids: set[str]) -> dict[str, bool]:
        from py_clob_client_v2.clob_types import OrdersScoringParams

        response = self.client.are_orders_scoring(
            OrdersScoringParams(orderIds=sorted(order_ids)))
        if (not isinstance(response, dict)
                or set(response) != order_ids
                or any(type(value) is not bool for value in response.values())):
            raise RuntimeError("fail-closed: malformed batch scoring response")
        return response


def validate_post_results(prepared: tuple[dict[str, Any], ...],
                          responses: tuple[dict[str, Any], ...]) -> set[str]:
    """Require both post-only legs to be live and hash-identical."""
    return _validate_live_post_results(prepared, responses, expected=2)


def _validate_live_post_results(prepared: tuple[dict[str, Any], ...],
                                responses: tuple[dict[str, Any], ...], *,
                                expected: int) -> set[str]:
    if len(prepared) != expected or len(responses) != expected:
        raise RuntimeError("fail-closed: unexpected post-only acknowledgement count")
    live: set[str] = set()
    for intent, response in zip(prepared, responses, strict=True):
        if not isinstance(response, dict):
            raise RuntimeError("fail-closed: malformed order acknowledgement")
        order_id = str(response.get("orderID") or "")
        status = str(response.get("status") or "").lower()
        if order_id != intent["order_id"]:
            raise RuntimeError("fail-closed: returned order ID differs from signed hash")
        if response.get("success") is not True or status != "live":
            raise RuntimeError("fail-closed: both post-only legs must become live")
        live.add(order_id)
    if len(live) != expected:
        raise RuntimeError("fail-closed: post-only acknowledgement IDs are not distinct")
    return live


class OwnerQuoteCycle:
    def __init__(self, *, gateway: Any, store: Any, recovery: Any,
                 canceller: Any, heartbeat_client: Any,
                 market_ws: Any, user_ws: Any, credentials: UserCredentials,
                 heartbeat_interval: float = 5.0, ready_timeout: float = 10.0,
                 quote_guard: Any | None = None, reprice_interval: float = 10.0,
                 scoring_buffer: float = 2.0,
                 break_even_exit_hold_sec: float = 600.0,
                 inventory_coordinator: Any | None = None,
                 ctf_coordinator: Any | None = None,
                 merge_executor: Any | None = None):
        self.gateway = gateway
        self.store = store
        self.recovery = recovery
        self.canceller = canceller
        self.heartbeat_client = heartbeat_client
        self.market_ws = market_ws
        self.user_ws = user_ws
        self.credentials = credentials
        self.heartbeat_interval = heartbeat_interval
        self.ready_timeout = ready_timeout
        self.quote_guard = quote_guard
        self.reprice_interval = reprice_interval
        self.scoring_buffer = scoring_buffer
        self.break_even_exit_hold_sec = break_even_exit_hold_sec
        self.inventory_coordinator = inventory_coordinator
        self.ctf_coordinator = ctf_coordinator
        self.merge_executor = merge_executor
        if (reprice_interval <= 0 or scoring_buffer < 0
                or break_even_exit_hold_sec <= 0):
            raise ValueError("invalid quote-monitor timing")

    @staticmethod
    def _confirmed_owned_buy_fills(snapshot: Any, state: UserRiskState,
                                   order_ids: set[str], *,
                                   baseline_positions: dict[str, float] | None = None
                                   ) -> tuple[Any, ...]:
        """Extract only this cycle's fills, backed by an observed inventory delta.

        CLOB trade rows can aggregate multiple makers.  An order ID in such a
        row is necessary but not sufficient proof that this farm acquired
        inventory.  Before a break-even exit is allowed, the Data API position
        must also have increased by the exact confirmed bot-fill quantity.
        """
        if snapshot is None:
            return ()
        result: list[Any] = []
        seen: set[tuple[str, str]] = set()
        for payload in snapshot.trades:
            if _trade_status(payload.get("status")) != "CONFIRMED":
                continue
            event = UserEvent("trade", str(payload.get("market") or ""), payload)
            for fill in _fill_records(event, state):
                key = (fill.trade_id, fill.order_id)
                if (key not in seen and fill.order_id in order_ids
                        and fill.side == "BUY"):
                    seen.add(key)
                    result.append(fill)
        if not result or baseline_positions is None:
            return tuple(result)

        current_positions = {
            str(row.get("asset") or ""): float(row.get("size") or 0)
            for row in snapshot.positions
        }
        required_by_token: dict[str, float] = {}
        for fill in result:
            required_by_token[fill.token_id] = (
                required_by_token.get(fill.token_id, 0) + fill.size)
        for token_id, required in required_by_token.items():
            delta = current_positions.get(token_id, 0) - baseline_positions.get(token_id, 0)
            if delta + 1e-9 < required:
                return ()
        return tuple(result)

    async def _hold_break_even_exit(self, exit_ids: set[str],
                                    condition_ids: tuple[str, ...]) -> tuple[str, int]:
        """Keep a bounded exact-price exit alive until filled or its safe timeout.

        This deliberately never reprices below the confirmed buy price.  If the
        price cannot be recovered, the order is cancelled and the inventory is
        left visible for the owner rather than silently accepting a loss.
        """
        stop = asyncio.Event()
        heartbeat_id = ""

        async def heartbeat() -> None:
            nonlocal heartbeat_id
            while not stop.is_set():
                response = await asyncio.to_thread(
                    self.heartbeat_client.post_heartbeat, heartbeat_id)
                heartbeat_id = (str(response.get("heartbeat_id") or "")
                                if isinstance(response, dict) else "")
                if not heartbeat_id:
                    raise RuntimeError("break-even exit heartbeat rejected")
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.heartbeat_interval)
                except asyncio.TimeoutError:
                    pass

        task = asyncio.create_task(heartbeat(), name="owner-break-even-exit-heartbeat")
        deadline = time.monotonic() + self.break_even_exit_hold_sec
        state = UserRiskState()
        await asyncio.to_thread(self.store.hydrate_state, state, condition_ids)
        try:
            while time.monotonic() < deadline:
                if task.done():
                    task.result()
                snapshot = await self.recovery.reconciler.fetch()
                open_ids = {str(row.get("id") or "") for row in snapshot.orders}
                if not exit_ids <= open_ids:
                    # A disappearance is only success when a confirmed SELL
                    # trade proves it; an unverified disappearance is unsafe.
                    sells = [fill for row in snapshot.trades
                             if _trade_status(row.get("status")) == "CONFIRMED"
                             for fill in _fill_records(
                                 UserEvent("trade", str(row.get("market") or ""), row),
                                 state)
                             if fill.order_id in exit_ids and fill.side == "SELL"]
                    sold_ids = {fill.order_id for fill in sells}
                    if not (exit_ids & open_ids) and sold_ids == exit_ids:
                        return "PULL_BREAK_EVEN_EXIT_FILLED", 0
                    remaining = exit_ids & open_ids
                    canceled = await self.canceller.cancel(remaining) if remaining else 0
                    if remaining:
                        await asyncio.to_thread(
                            self.store.mark_orders_status, remaining,
                            "CANCEL_REQUESTED")
                    return "KILL_BREAK_EVEN_EXIT_UNVERIFIED", canceled
                await asyncio.sleep(min(2.0, max(deadline - time.monotonic(), 0.0)))
            canceled = await self.canceller.cancel(exit_ids)
            await asyncio.to_thread(
                self.store.mark_orders_status, exit_ids, "CANCEL_REQUESTED")
            return "PULL_BREAK_EVEN_EXIT_TIMEOUT", canceled
        except Exception as exc:
            try:
                canceled = await self.canceller.cancel(exit_ids)
                await asyncio.to_thread(
                    self.store.mark_orders_status, exit_ids, "CANCEL_REQUESTED")
            except Exception:
                canceled = 0
            return f"KILL_BREAK_EVEN_EXIT_FAILED:{_safe_exception_label(exc)}", canceled
        finally:
            stop.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _place_break_even_exit(self, plan: QuotePlan, ticks: dict[str, float],
                                     source_order_ids: set[str], snapshot: Any) -> tuple[str, int]:
        """Post, persist, and hold exact-price exits for confirmed farm fills."""
        state = UserRiskState()
        await asyncio.to_thread(self.store.hydrate_state, state, (plan.condition_id,))
        fills = self._confirmed_owned_buy_fills(snapshot, state, source_order_ids)
        if not fills:
            return "KILL_BREAK_EVEN_EXIT_FILL_UNAVAILABLE", 0
        try:
            prepared = await asyncio.to_thread(
                self.gateway.prepare_break_even_exit, fills, ticks)
            intents = tuple({key: value for key, value in item.items() if key != "signed"}
                            for item in prepared)
            await asyncio.to_thread(
                self.store.register_signed_intents, plan.condition_id, intents)
            responses = await asyncio.to_thread(self.gateway.post, prepared)
            exit_ids = _validate_live_post_results(prepared, responses,
                                                   expected=len(prepared))
            for order_id in exit_ids:
                await asyncio.to_thread(self.store.mark_post_result, order_id, "LIVE")
        except Exception as exc:
            return f"KILL_BREAK_EVEN_EXIT_POST_FAILED:{_safe_exception_label(exc)}", 0
        return await self._hold_break_even_exit(exit_ids, (plan.condition_id,))

    async def run(self, plan: QuotePlan, ticks: dict[str, float],
                  hold_sec: float, *,
                  external_stop: asyncio.Event | None = None) -> CycleResult:
        if hold_sec <= 0:
            raise ValueError("hold_sec must be positive")
        condition_ids = (plan.condition_id,)
        state = UserRiskState()
        await asyncio.to_thread(self.store.hydrate_state, state, condition_ids)
        initial = await self.recovery.run(state, condition_ids)
        if not initial.safe_resume:
            inventory_state = "PENDING_RECONCILIATION"
            if (self.inventory_coordinator is not None
                    and any(abs(value) > 1e-9
                            for value in state.shares_by_token.values())):
                try:
                    decision = await asyncio.to_thread(
                        self.inventory_coordinator.record_state,
                        plan.condition_id, plan.legs[0].token_id,
                        plan.legs[1].token_id, state)
                    if self.ctf_coordinator is not None:
                        await asyncio.to_thread(
                            self.ctf_coordinator.record_for_decision, decision)
                    inventory_state = decision.state
                except Exception:
                    return CycleResult("KILL_INVENTORY_PERSISTENCE_FAILED",
                                       0, 0, False, 0, "UNKNOWN")
                if self.merge_executor is not None:
                    try:
                        merged = await asyncio.to_thread(
                            self.merge_executor.execute, decision,
                            stable_snapshots=initial.snapshots)
                    except Exception:
                        return CycleResult("KILL_INVENTORY_MERGE_FAILED",
                                           0, 0, False, 0, inventory_state)
                    if merged is not None:
                        return CycleResult(
                            "PULL_MERGE_CONFIRMED_RECONCILE", 0, 0, False,
                            0, "FLAT_PENDING_RECONCILIATION")
            return CycleResult(initial.action, 0, 0, False, 0, inventory_state)

        baseline_positions = {
            str(row.get("asset") or ""): float(row.get("size") or 0)
            for row in (initial.snapshot.positions if initial.snapshot is not None else ())
        }

        stop = asyncio.Event()
        market_ready = asyncio.Event()
        user_ready = asyncio.Event()
        heartbeat_ready = asyncio.Event()
        market_state = PaperStreamState()
        prepared: tuple[dict[str, Any], ...] = ()
        active: set[str] = set()
        canceled = 0
        scoring = 0
        action = "HOLD_TIMEOUT"

        async def market_handler(event: MarketEvent) -> None:
            nonlocal action
            if event.kind == "reconnect":
                action = "KILL_MARKET_WS_RECONNECT"
                stop.set()
                return
            next_action = apply_paper_event(market_state, plan, event)
            if next_action.startswith("KILL_") or next_action == "PULL_POSSIBLE_FILL":
                action = next_action
                stop.set()

        async def user_handler(event: UserEvent) -> None:
            nonlocal action
            if event.kind == "reconnect":
                action = "KILL_USER_WS_RECONNECT"
                stop.set()
                return
            try:
                next_action = apply_user_event(state, event)
                if event.kind in {"order", "trade"}:
                    await asyncio.to_thread(self.store.record_event, event, state)
                    if (event.kind == "trade" and
                            _trade_status(event.payload.get("status"))
                            in TERMINAL_TRADE_STATUSES):
                        state.fills_by_trade.pop(str(event.payload.get("id") or ""), None)
            except Exception:
                action = "KILL_USER_EVENT"
                stop.set()
                return
            if next_action == "ORDER_CANCELLED":
                action = "PULL_ORDER_CANCELLED"
                stop.set()
                return
            if next_action == "TRADE_FAILED":
                action = "PULL_TRADE_FAILED"
                stop.set()
                return
            if next_action.startswith("KILL_") or next_action.startswith("PULL_"):
                action = next_action
                stop.set()

        async def heartbeat() -> None:
            nonlocal action
            heartbeat_id = ""
            while not stop.is_set():
                try:
                    response = await asyncio.to_thread(
                        self.heartbeat_client.post_heartbeat, heartbeat_id)
                    next_id = (str(response.get("heartbeat_id") or "")
                               if isinstance(response, dict) else "")
                    if not next_id:
                        raise RuntimeError("heartbeat rejected")
                    heartbeat_id = next_id
                    heartbeat_ready.set()
                except Exception:
                    action = "KILL_HEARTBEAT_FAILED"
                    stop.set()
                    return
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.heartbeat_interval)
                except asyncio.TimeoutError:
                    pass

        async def operator_stop() -> None:
            nonlocal action
            if external_stop is None:
                return
            await external_stop.wait()
            action = "PULL_OPERATOR_STOP"
            stop.set()

        async def scoring_monitor() -> None:
            nonlocal action, scoring
            delay = max(float(plan.moas) + self.scoring_buffer, 0.0)
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
                return
            except asyncio.TimeoutError:
                pass
            try:
                scores = await asyncio.to_thread(self.gateway.scoring, active)
                scoring = sum(scores.values())
                if scoring != len(active):
                    action = "PULL_NOT_SCORING"
                    stop.set()
                else:
                    action = "HOLD_SCORING"
            except Exception:
                action = "KILL_SCORING_CHECK_FAILED"
                stop.set()

        async def reprice_monitor() -> None:
            nonlocal action
            if self.quote_guard is None:
                return
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), timeout=self.reprice_interval)
                    return
                except asyncio.TimeoutError:
                    pass
                try:
                    valid = await asyncio.to_thread(
                        self.quote_guard.quote_still_valid, plan)
                except Exception:
                    action = "KILL_REPRICE_CHECK_FAILED"
                    stop.set()
                    return
                if not valid:
                    action = "PULL_REPRICE"
                    stop.set()
                    return

        tasks = [
            asyncio.create_task(self.market_ws.run(
                plan.condition_id, tuple(leg.token_id for leg in plan.legs),
                market_handler, stop, market_ready), name="owner-market-ws"),
            asyncio.create_task(self.user_ws.run(
                self.credentials, condition_ids, user_handler, stop, None, user_ready),
                name="owner-user-ws"),
            asyncio.create_task(heartbeat(), name="owner-rest-heartbeat"),
        ]
        if external_stop is not None:
            tasks.append(asyncio.create_task(
                operator_stop(), name="owner-operator-stop"))
        failure_stage = "SAFETY_READY"
        try:
            ready = asyncio.gather(
                market_ready.wait(), user_ready.wait(), heartbeat_ready.wait())
            stopped = asyncio.create_task(stop.wait())
            done, _ = await asyncio.wait(
                (ready, stopped), timeout=self.ready_timeout,
                return_when=asyncio.FIRST_COMPLETED)
            if not done:
                ready.cancel()
                stopped.cancel()
                await asyncio.gather(ready, stopped, return_exceptions=True)
                raise asyncio.TimeoutError
            if stopped in done:
                ready.cancel()
                await asyncio.gather(ready, return_exceptions=True)
                if action == "PULL_OPERATOR_STOP":
                    raise _OperatorStop
                raise RuntimeError("fail-closed: safety channel stopped before post")
            stopped.cancel()
            await asyncio.gather(stopped, return_exceptions=True)
            if stop.is_set():
                if action == "PULL_OPERATOR_STOP":
                    raise _OperatorStop
                raise RuntimeError("fail-closed: safety channel stopped before post")

            failure_stage = "PREPARE"
            prepared = await asyncio.to_thread(self.gateway.prepare, plan, ticks)
            intents = tuple({key: value for key, value in item.items() if key != "signed"}
                            for item in prepared)
            failure_stage = "PERSIST_INTENTS"
            await asyncio.to_thread(
                self.store.register_signed_intents, plan.condition_id, intents)
            failure_stage = "POST"
            responses = await asyncio.to_thread(self.gateway.post, prepared)
            acknowledged: list[dict[str, Any]] = []
            for intent, response in zip(prepared, responses, strict=True):
                if not isinstance(response, dict) or response.get("success") is not True:
                    continue
                returned_id = str(response.get("orderID") or "")
                if not returned_id:
                    continue
                active.add(returned_id)
                acknowledged.append({
                    **{key: value for key, value in intent.items() if key != "signed"},
                    "order_id": returned_id,
                })
            if acknowledged:
                failure_stage = "PERSIST_ACKNOWLEDGED"
                await asyncio.to_thread(
                    self.store.register_signed_intents, plan.condition_id,
                    tuple(acknowledged))
            failure_stage = "VALIDATE_POST"
            active = validate_post_results(prepared, responses)
            failure_stage = "PERSIST_LIVE"
            for order_id in active:
                await asyncio.to_thread(self.store.mark_post_result, order_id, "LIVE")
            tasks.extend((
                asyncio.create_task(scoring_monitor(), name="owner-scoring-check"),
                asyncio.create_task(reprice_monitor(), name="owner-reprice-check"),
            ))
            try:
                failure_stage = "HOLD"
                await asyncio.wait_for(stop.wait(), timeout=hold_sec)
            except asyncio.TimeoutError:
                if scoring != len(active):
                    action = "HOLD_TIMEOUT"
        except _OperatorStop:
            pass
        except asyncio.TimeoutError:
            action = "KILL_SAFETY_CHANNEL_TIMEOUT"
        except Exception as exc:
            if not action.startswith("KILL_"):
                # The child output is intentionally not exposed because an SDK
                # exception can include request context.  A fixed stage and
                # exception class are enough to diagnose a retryable failure
                # without disclosing a signed order or credential.
                action = (f"KILL_QUOTE_CYCLE_FAILED:{failure_stage}:"
                          f"{_safe_exception_label(exc)}")
        finally:
            stop.set()
            if active:
                try:
                    canceled = await self.canceller.cancel(active)
                    await asyncio.to_thread(
                        self.store.mark_orders_status, active, "CANCEL_REQUESTED")
                except Exception:
                    action = "KILL_CANCEL_FAILED"
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        cleanup_state = UserRiskState()
        cleanup = await self.recovery.run(cleanup_state, condition_ids)
        safe_cleanup = cleanup.safe_resume
        if cleanup.safe_resume and active:
            await asyncio.to_thread(
                self.store.mark_orders_status, active, "CLOSED_RECONCILED")

        # A confirmed farm BUY is inventory, not a normal reprice signal.  Post
        # an exact-price SELL only after REST reconciliation proves the fill.
        # The exit holds its own heartbeat and never reprices below break-even.
        await asyncio.to_thread(self.store.hydrate_state, cleanup_state, condition_ids)
        confirmed_fills = self._confirmed_owned_buy_fills(
            cleanup.snapshot, cleanup_state, active,
            baseline_positions=baseline_positions)
        if confirmed_fills:
            exit_action, exit_canceled = await self._place_break_even_exit(
                plan, ticks, active, cleanup.snapshot)
            return CycleResult(exit_action, len(active), canceled + exit_canceled,
                               False, scoring, "BREAK_EVEN_EXIT")

        inventory_state = ""
        if self.inventory_coordinator is not None:
            source_state = (state if any(abs(value) > 1e-9
                                        for value in state.shares_by_token.values())
                            else cleanup_state)
            if (cleanup.safe_resume or any(abs(value) > 1e-9
                                           for value in source_state.shares_by_token.values())):
                try:
                    decision = await asyncio.to_thread(
                        self.inventory_coordinator.record_state,
                        plan.condition_id, plan.legs[0].token_id,
                        plan.legs[1].token_id, source_state,
                        resolved=market_state.resolved)
                    if self.ctf_coordinator is not None:
                        await asyncio.to_thread(
                            self.ctf_coordinator.record_for_decision, decision)
                    inventory_state = decision.state
                    if safe_cleanup and not decision.can_resume:
                        action = "KILL_INVENTORY_RESUME_MISMATCH"
                        safe_cleanup = False
                except Exception:
                    action = "KILL_INVENTORY_PERSISTENCE_FAILED"
                    safe_cleanup = False
                if (self.merge_executor is not None
                        and inventory_state not in {"", "UNKNOWN"}):
                    try:
                        merged = await asyncio.to_thread(
                            self.merge_executor.execute, decision,
                            stable_snapshots=cleanup.snapshots)
                    except Exception:
                        action = "KILL_INVENTORY_MERGE_FAILED"
                        safe_cleanup = False
                    else:
                        if merged is not None:
                            action = "PULL_MERGE_CONFIRMED_RECONCILE"
                            inventory_state = "FLAT_PENDING_RECONCILIATION"
                            safe_cleanup = False
            elif not safe_cleanup:
                inventory_state = "PENDING_RECONCILIATION"
        return CycleResult(action, len(active), canceled, safe_cleanup,
                           scoring, inventory_state)


class OwnerInventoryGate:
    """Reconcile and optionally merge inventory without an order-posting API."""

    def __init__(self, *, store: Any, recovery: Any,
                 inventory_coordinator: Any, ctf_coordinator: Any,
                 merge_executor: Any):
        self.store = store
        self.recovery = recovery
        self.inventory_coordinator = inventory_coordinator
        self.ctf_coordinator = ctf_coordinator
        self.merge_executor = merge_executor

    async def run(self, plan: QuotePlan) -> InventoryGateResult:
        condition_ids = (plan.condition_id,)
        state = UserRiskState()
        await asyncio.to_thread(self.store.hydrate_state, state, condition_ids)
        recovery = await self.recovery.run(state, condition_ids)
        if recovery.safe_resume:
            return InventoryGateResult(
                "HOLD_INVENTORY_FLAT", True, recovery.snapshots, "FLAT")
        if recovery.action != "PULL_RECONCILED_POSITION":
            return InventoryGateResult(
                recovery.action, False, recovery.snapshots,
                "PENDING_RECONCILIATION")
        try:
            decision = await asyncio.to_thread(
                self.inventory_coordinator.record_state,
                plan.condition_id, plan.legs[0].token_id,
                plan.legs[1].token_id, state)
            await asyncio.to_thread(
                self.ctf_coordinator.record_for_decision, decision)
        except Exception:
            return InventoryGateResult(
                "KILL_INVENTORY_PERSISTENCE_FAILED", False,
                recovery.snapshots, "UNKNOWN")
        try:
            merged = await asyncio.to_thread(
                self.merge_executor.execute, decision,
                stable_snapshots=recovery.snapshots)
        except Exception:
            return InventoryGateResult(
                "KILL_INVENTORY_MERGE_FAILED", False,
                recovery.snapshots, decision.state)
        if merged is not None:
            return InventoryGateResult(
                "PULL_MERGE_CONFIRMED_RECONCILE", False,
                recovery.snapshots, "FLAT_PENDING_RECONCILIATION", True)
        return InventoryGateResult(
            f"PULL_{decision.action}", False, recovery.snapshots,
            decision.state)


class OwnerQuoteSession:
    """Finite reprice session; only a clean PULL_REPRICE may start a new cycle."""

    def __init__(self, cycle: OwnerQuoteCycle, plan_source: PublicPlanSource,
                 *, reprice_cooldown: float = 2.0):
        if reprice_cooldown < 0:
            raise ValueError("reprice_cooldown cannot be negative")
        self.cycle = cycle
        self.plan_source = plan_source
        self.reprice_cooldown = reprice_cooldown

    async def run(self, *, session_sec: float, max_cycles: int,
                  external_stop: asyncio.Event | None = None) -> SessionResult:
        if session_sec <= 0 or not 1 <= max_cycles <= 10:
            raise ValueError("invalid finite session limits")
        deadline = time.monotonic() + session_sec
        cycles = posted = canceled = scoring = 0
        safe = False
        inventory_state = ""
        action = "HOLD_SESSION_TIMEOUT"
        while cycles < max_cycles:
            if external_stop is not None and external_stop.is_set():
                action = "PULL_OPERATOR_STOP"
                safe = True
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            try:
                plan, ticks = await asyncio.to_thread(self.plan_source.snapshot)
            except Exception:
                action = "KILL_SESSION_PLAN_FAILED"
                break
            cycles += 1
            result = await self.cycle.run(
                plan, ticks, remaining, external_stop=external_stop)
            posted += result.posted
            canceled += result.canceled_requested
            scoring += 1 if result.scoring == 2 else 0
            safe = result.safe_cleanup
            inventory_state = result.inventory_state
            action = result.action
            if action != "PULL_REPRICE" or not safe:
                break
            if cycles >= max_cycles:
                action = "KILL_SESSION_REPRICE_LIMIT"
                break
            remaining = deadline - time.monotonic()
            if remaining <= self.reprice_cooldown:
                action = "HOLD_SESSION_TIMEOUT"
                break
            await asyncio.sleep(self.reprice_cooldown)
        return SessionResult(action, cycles, posted, canceled, scoring, safe,
                             inventory_state)


async def run_session_until_signal(session: OwnerQuoteSession, *,
                                   session_sec: float,
                                   max_cycles: int) -> SessionResult:
    """Run a live session with SIGINT/SIGTERM mapped to guarded cleanup."""
    import signal

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
            installed.append(sig)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        return await session.run(
            session_sec=session_sec, max_cycles=max_cycles,
            external_stop=stop)
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)


def _spike_config(args: argparse.Namespace) -> OwnerSpikeConfig:
    namespace = argparse.Namespace(mode="auth", token_id="", price=.01,
                                  size=1.0, neg_risk=args.neg_risk)
    return OwnerSpikeConfig.from_env(namespace)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("paper", "armed", "session", "inventory",
                                           "unwind"),
                        default="paper")
    parser.add_argument("--condition-id", default=os.getenv("PHASE2_CONDITION_ID", ""))
    parser.add_argument("--yes-token-id", default=os.getenv("PHASE2_YES_TOKEN_ID", ""))
    parser.add_argument("--no-token-id", default=os.getenv("PHASE2_NO_TOKEN_ID", ""))
    parser.add_argument("--size", type=float, default=MAX_FARM_SHARES)
    parser.add_argument("--max-capital", type=float, default=MAX_FARM_CAPITAL_USD)
    parser.add_argument("--hold-seconds", type=float, default=30)
    parser.add_argument("--max-cycles", type=int, default=3)
    parser.add_argument("--reprice-interval", type=float, default=10)
    parser.add_argument("--reprice-cooldown", type=float, default=2)
    parser.add_argument("--break-even-exit-hold-seconds", type=float,
                        default=float(os.getenv(
                            "PHASE2_BREAK_EVEN_EXIT_HOLD_SEC", "600")))
    parser.add_argument("--neg-risk", action="store_true")
    parser.add_argument("--auto-merge", action="store_true",
                        help="owner-arm exact paired inventory merges")
    parser.add_argument("--max-unwind-loss", type=float, default=1.0)
    parser.add_argument("--database-url", default=os.getenv("PHASE2_DATABASE_URL", ""))
    return parser


def main() -> int:
    args = build_parser().parse_args()
    config = QuoterConfig(args.condition_id, args.yes_token_id, args.no_token_id,
                          args.size, args.max_capital, args.neg_risk)
    config.validate()
    plan = tops = None
    if args.mode not in {"inventory", "unwind"}:
        api = PublicQuoterAPI()
        try:
            market, compact, books = api.snapshot(config)
            plan, tops = build_plan(config, market, compact, books)
        finally:
            api.close()
    else:
        plan = QuotePlan(args.condition_id, (
            # Prices are deliberately inert: inventory mode never signs orders.
            QuoteLeg("YES", args.yes_token_id, 0.0, 0.0),
            QuoteLeg("NO", args.no_token_id, 0.0, 0.0),
        ), 0.0, 0.0, 0)
    if args.mode == "paper":
        print(json.dumps({
            "mode": "paper", "action": "READY_NO_SIGNING",
            "condition_id": plan.condition_id,
            "capital_usd": round(plan.total_notional, 4),
            "quotes": {leg.outcome: {"price": leg.price, "size": leg.size}
                       for leg in plan.legs},
        }, separators=(",", ":"), sort_keys=True))
        return 0

    if args.mode == "inventory" and not args.auto_merge:
        raise ValueError("inventory mode requires --auto-merge")
    if args.mode == "unwind":
        from .unwind import UNWIND_CONFIRMATION
        if args.auto_merge:
            raise ValueError("unwind mode cannot be combined with --auto-merge")
        if os.getenv("PHASE2_UNWIND_CONFIRMATION", "") != UNWIND_CONFIRMATION:
            raise ValueError("unwind mode requires the maker-only confirmation")

    if os.getenv("PHASE2_LIVE_CONFIRMATION", "") != LIVE_CONFIRMATION:
        raise ValueError("armed mode requires the real-money confirmation")
    if os.getenv("PHASE2_AUTOMATION_CONFIRMATION", "") != AUTOMATION_CONFIRMATION:
        raise ValueError("armed mode requires the automation confirmation")
    if not args.database_url:
        raise ValueError("armed mode requires PHASE2_DATABASE_URL")
    import httpx
    geoblock = httpx.get("https://polymarket.com/api/geoblock", timeout=10)
    geoblock.raise_for_status()
    assert_geoblock_allowed(geoblock.json())

    spike = _spike_config(args)
    spike.validate()
    client = _client(spike)
    credentials = UserCredentials.from_env()
    credentials.validate()
    store = Phase2Store(args.database_url)
    store.create_schema()
    from .inventory import InventoryCoordinator
    from .ctf import CtfProposalCoordinator
    inventory_coordinator = InventoryCoordinator(store)
    ctf_coordinator = CtfProposalCoordinator(store, neg_risk=args.neg_risk)
    merge_executor = None
    if args.auto_merge:
        if spike.signer_backend != "local":
            raise ValueError(
                "auto-merge is disabled for the policy-scoped Turnkey signer")
        from py_builder_relayer_client.client import RelayClient
        from py_builder_relayer_client.signer import Signer
        from py_builder_signing_sdk.config import BuilderConfig
        from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds
        from .inventory_relayer import (
            AUTO_MERGE_CONFIRMATION, PairedMergeExecutor,
            PolygonInventorySource,
        )
        required = {
            "PHASE2_BUILDER_API_KEY": os.getenv("PHASE2_BUILDER_API_KEY", ""),
            "PHASE2_BUILDER_SECRET": os.getenv("PHASE2_BUILDER_SECRET", ""),
            "PHASE2_BUILDER_PASSPHRASE": os.getenv(
                "PHASE2_BUILDER_PASSPHRASE", ""),
            "PHASE2_OWNER_EOA": os.getenv("PHASE2_OWNER_EOA", ""),
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ValueError("auto-merge missing config: " + ", ".join(missing))
        builder = BuilderConfig(local_builder_creds=BuilderApiKeyCreds(
            key=required["PHASE2_BUILDER_API_KEY"],
            secret=required["PHASE2_BUILDER_SECRET"],
            passphrase=required["PHASE2_BUILDER_PASSPHRASE"],
        ))
        relayer = RelayClient(
            os.getenv("PHASE2_RELAYER_URL",
                      "https://relayer-v2.polymarket.com"),
            137, private_key=spike.private_key, builder_config=builder,
            rpc_url=os.getenv("PHASE2_RPC_URL", "https://polygon.drpc.org"),
        )
        if (relayer.get_expected_deposit_wallet().lower()
                != spike.deposit_wallet.lower()):
            raise RuntimeError("fail-closed: auto-merge wallet mismatch")
        signer = Signer(spike.private_key, 137)
        source = PolygonInventorySource(
            spike.deposit_wallet, plan.legs[0].token_id,
            plan.legs[1].token_id, neg_risk=args.neg_risk,
            rpc_url=os.getenv("PHASE2_RPC_URL", "https://polygon.drpc.org"),
        )
        merge_executor = PairedMergeExecutor(
            store=store, signer=signer, relayer=relayer,
            inventory_source=source, owner=required["PHASE2_OWNER_EOA"],
            wallet=spike.deposit_wallet, neg_risk=args.neg_risk,
            confirmation=os.getenv("PHASE2_AUTO_MERGE_CONFIRMATION", ""),
            max_merge_shares=float(os.getenv(
                "PHASE2_AUTO_MERGE_MAX_SHARES", "5")),
        )
    reconciler = RestReconciler(client, spike.deposit_wallet, (plan.condition_id,))
    canceller = ClobCancellationAdapter(client)
    recovery = RecoveryController(reconciler, store, canceller, RecoveryPolicy())
    if args.mode == "inventory":
        result = asyncio.run(OwnerInventoryGate(
            store=store, recovery=recovery,
            inventory_coordinator=inventory_coordinator,
            ctf_coordinator=ctf_coordinator,
            merge_executor=merge_executor,
        ).run(plan))
        print(json.dumps(result.__dict__, separators=(",", ":"), sort_keys=True))
        return (0 if result.safe_cleanup
                or result.action == "PULL_MERGE_CONFIRMED_RECONCILE" else 1)
    if args.mode == "unwind":
        from .inventory_relayer import PolygonInventorySource
        from .unwind import (OwnerUnwindCycle, PublicUnwindPlanSource,
                             UnwindPolicy, LiveUnwindGateway)
        unwind_policy = UnwindPolicy(
            max_shares=args.size, max_loss_usd=args.max_unwind_loss)
        unwind_source = PublicUnwindPlanSource(
            config, stable_confirmation=os.getenv(
                "PHASE2_UNWIND_CONFIRMATION", ""), policy=unwind_policy)
        try:
            result = asyncio.run(OwnerUnwindCycle(
                store=store, recovery=recovery, reconciler=reconciler,
                canceller=canceller, heartbeat_client=client,
                gateway=LiveUnwindGateway(client),
                inventory_coordinator=inventory_coordinator,
                inventory_source=PolygonInventorySource(
                    spike.deposit_wallet, args.yes_token_id, args.no_token_id,
                    neg_risk=args.neg_risk,
                    rpc_url=os.getenv("PHASE2_RPC_URL",
                                      "https://polygon.drpc.org")),
                plan_source=unwind_source, policy=unwind_policy,
            ).run(condition_id=args.condition_id,
                  yes_token_id=args.yes_token_id,
                  no_token_id=args.no_token_id,
                  hold_sec=args.hold_seconds))
        finally:
            unwind_source.close()
        print(json.dumps(result.__dict__, separators=(",", ":"), sort_keys=True))
        return 0 if result.safe_cleanup else 1
    assert_no_preexisting_open_orders(client)
    plan_source = PublicPlanSource(config) if args.mode == "session" else None
    cycle = OwnerQuoteCycle(
        gateway=LiveOrderGateway(client, neg_risk=args.neg_risk), store=store,
        recovery=recovery, canceller=canceller, heartbeat_client=client,
        market_ws=MarketWSClient(), user_ws=UserWSClient(), credentials=credentials,
        quote_guard=plan_source, reprice_interval=args.reprice_interval,
        break_even_exit_hold_sec=args.break_even_exit_hold_seconds,
        inventory_coordinator=inventory_coordinator,
        ctf_coordinator=ctf_coordinator,
        merge_executor=merge_executor,
    )
    try:
        if args.mode == "session":
            result = asyncio.run(run_session_until_signal(
                OwnerQuoteSession(
                    cycle, plan_source,
                    reprice_cooldown=args.reprice_cooldown),
                session_sec=args.hold_seconds,
                max_cycles=args.max_cycles))
        else:
            result = asyncio.run(cycle.run(
                plan, {name: top.tick for name, top in tops.items()},
                args.hold_seconds))
    finally:
        if plan_source is not None:
            plan_source.close()
    print(json.dumps(result.__dict__, separators=(",", ":"), sort_keys=True))
    return 0 if result.safe_cleanup and not result.action.startswith("KILL_") else 1


if __name__ == "__main__":
    raise SystemExit(main())
