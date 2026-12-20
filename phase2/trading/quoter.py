"""Orchestrate one guarded quote cycle."""

from __future__ import annotations

import asyncio
from typing import Any

from ..market_ws import MarketEvent, PaperStreamState, apply_paper_event
from ..quoter import (
    QuotePlan,
)
from ..recovery import (
    RecoveryResult,
)
from ..user_ws import (
    TERMINAL_TRADE_STATUSES,
    UserCredentials,
    UserEvent,
    UserRiskState,
    _trade_status,
    apply_user_event,
)
from .execution import _safe_exception_label, validate_post_results
from .exit_manager import ExitManager
from .heartbeat import maintain_heartbeat
from .models import CycleResult


class _OperatorStop(Exception):
    """Internal control flow: stop before posting without converting to KILL."""


class OwnerQuoteCycle:
    def __init__(
        self,
        *,
        gateway: Any,
        store: Any,
        recovery: Any,
        canceller: Any,
        heartbeat_client: Any,
        market_ws: Any,
        user_ws: Any,
        credentials: UserCredentials,
        heartbeat_interval: float = 5.0,
        ready_timeout: float = 10.0,
        quote_guard: Any | None = None,
        reprice_interval: float = 10.0,
        scoring_buffer: float = 2.0,
        break_even_exit_hold_sec: float = 600.0,
        inventory_coordinator: Any | None = None,
        ctf_coordinator: Any | None = None,
        merge_executor: Any | None = None,
    ):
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
        self.exits = ExitManager(
            gateway,
            store,
            recovery,
            canceller,
            heartbeat_client,
            heartbeat_interval,
            break_even_exit_hold_sec,
        )
        self.inventory_coordinator = inventory_coordinator
        self.ctf_coordinator = ctf_coordinator
        self.merge_executor = merge_executor
        if reprice_interval <= 0 or scoring_buffer < 0 or break_even_exit_hold_sec <= 0:
            raise ValueError("invalid quote-monitor timing")

    async def run(
        self,
        plan: QuotePlan,
        ticks: dict[str, float],
        hold_sec: float,
        *,
        external_stop: asyncio.Event | None = None,
    ) -> CycleResult:
        if hold_sec <= 0:
            raise ValueError("hold_sec must be positive")
        condition_ids = (plan.condition_id,)
        state = UserRiskState()
        await asyncio.to_thread(self.store.hydrate_state, state, condition_ids)
        initial = await self.recovery.run(state, condition_ids)
        if not initial.safe_resume:
            return await self._blocked_start(plan, state, initial)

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
                    if (
                        event.kind == "trade"
                        and _trade_status(event.payload.get("status")) in TERMINAL_TRADE_STATUSES
                    ):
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
            try:
                await maintain_heartbeat(
                    self.heartbeat_client, self.heartbeat_interval, stop, heartbeat_ready
                )
            except Exception:
                action = "KILL_HEARTBEAT_FAILED"
                stop.set()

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
                    valid = await asyncio.to_thread(self.quote_guard.quote_still_valid, plan)
                except Exception:
                    action = "KILL_REPRICE_CHECK_FAILED"
                    stop.set()
                    return
                if not valid:
                    action = "PULL_REPRICE"
                    stop.set()
                    return

        tasks = [
            asyncio.create_task(
                self.market_ws.run(
                    plan.condition_id,
                    tuple(leg.token_id for leg in plan.legs),
                    market_handler,
                    stop,
                    market_ready,
                ),
                name="owner-market-ws",
            ),
            asyncio.create_task(
                self.user_ws.run(
                    self.credentials, condition_ids, user_handler, stop, None, user_ready
                ),
                name="owner-user-ws",
            ),
            asyncio.create_task(heartbeat(), name="owner-rest-heartbeat"),
        ]
        if external_stop is not None:
            tasks.append(asyncio.create_task(operator_stop(), name="owner-operator-stop"))
        failure_stage = "SAFETY_READY"
        try:
            ready = asyncio.gather(market_ready.wait(), user_ready.wait(), heartbeat_ready.wait())
            stopped = asyncio.create_task(stop.wait())
            done, _ = await asyncio.wait(
                (ready, stopped), timeout=self.ready_timeout, return_when=asyncio.FIRST_COMPLETED
            )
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
            intents = tuple(
                {key: value for key, value in item.items() if key != "signed"} for item in prepared
            )
            failure_stage = "PERSIST_INTENTS"
            await asyncio.to_thread(self.store.register_signed_intents, plan.condition_id, intents)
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
                acknowledged.append(
                    {
                        **{key: value for key, value in intent.items() if key != "signed"},
                        "order_id": returned_id,
                    }
                )
            if acknowledged:
                failure_stage = "PERSIST_ACKNOWLEDGED"
                await asyncio.to_thread(
                    self.store.register_signed_intents, plan.condition_id, tuple(acknowledged)
                )
            failure_stage = "VALIDATE_POST"
            active = validate_post_results(prepared, responses)
            failure_stage = "PERSIST_LIVE"
            for order_id in active:
                await asyncio.to_thread(self.store.mark_post_result, order_id, "LIVE")
            tasks.extend(
                (
                    asyncio.create_task(scoring_monitor(), name="owner-scoring-check"),
                    asyncio.create_task(reprice_monitor(), name="owner-reprice-check"),
                )
            )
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
                action = f"KILL_QUOTE_CYCLE_FAILED:{failure_stage}:{_safe_exception_label(exc)}"
        finally:
            stop.set()
            if active:
                try:
                    canceled = await self.canceller.cancel(active)
                    await asyncio.to_thread(
                        self.store.mark_orders_status, active, "CANCEL_REQUESTED"
                    )
                except Exception:
                    action = "KILL_CANCEL_FAILED"
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

        return await self._finish(
            plan, ticks, state, market_state, baseline_positions, active, canceled, scoring, action
        )

    async def _blocked_start(
        self, plan: QuotePlan, state: UserRiskState, initial: RecoveryResult
    ) -> CycleResult:
        inventory_state = "PENDING_RECONCILIATION"
        if self.inventory_coordinator is not None and any(
            abs(value) > 1e-9 for value in state.shares_by_token.values()
        ):
            try:
                decision = await asyncio.to_thread(
                    self.inventory_coordinator.record_state,
                    plan.condition_id,
                    plan.legs[0].token_id,
                    plan.legs[1].token_id,
                    state,
                )
                if self.ctf_coordinator is not None:
                    await asyncio.to_thread(self.ctf_coordinator.record_for_decision, decision)
                inventory_state = decision.state
            except Exception:
                return CycleResult("KILL_INVENTORY_PERSISTENCE_FAILED", 0, 0, False, 0, "UNKNOWN")
            if self.merge_executor is not None:
                try:
                    merged = await asyncio.to_thread(
                        self.merge_executor.execute, decision, stable_snapshots=initial.snapshots
                    )
                except Exception:
                    return CycleResult(
                        "KILL_INVENTORY_MERGE_FAILED", 0, 0, False, 0, inventory_state
                    )
                if merged is not None:
                    return CycleResult(
                        "PULL_MERGE_CONFIRMED_RECONCILE",
                        0,
                        0,
                        False,
                        0,
                        "FLAT_PENDING_RECONCILIATION",
                    )
        return CycleResult(initial.action, 0, 0, False, 0, inventory_state)

    async def _finish(
        self,
        plan: QuotePlan,
        ticks: dict[str, float],
        state: UserRiskState,
        market_state: PaperStreamState,
        baseline_positions: dict[str, float],
        active: set[str],
        canceled: int,
        scoring: int,
        action: str,
    ) -> CycleResult:
        condition_ids = (plan.condition_id,)
        cleanup_state = UserRiskState()
        cleanup = await self.recovery.run(cleanup_state, condition_ids)
        safe_cleanup = cleanup.safe_resume
        if cleanup.safe_resume and active:
            await asyncio.to_thread(self.store.mark_orders_status, active, "CLOSED_RECONCILED")

        # A confirmed farm BUY is inventory, not a normal reprice signal.  Post
        # an exact-price SELL only after REST reconciliation proves the fill.
        # The exit holds its own heartbeat and never reprices below break-even.
        await asyncio.to_thread(self.store.hydrate_state, cleanup_state, condition_ids)
        confirmed_fills = self.exits.confirmed_owned_buy_fills(
            cleanup.snapshot, cleanup_state, active, baseline_positions=baseline_positions
        )
        if confirmed_fills:
            exit_action, exit_canceled = await self.exits.place_break_even_exit(
                plan, ticks, active, cleanup.snapshot
            )
            return CycleResult(
                exit_action,
                len(active),
                canceled + exit_canceled,
                False,
                scoring,
                "BREAK_EVEN_EXIT",
            )

        inventory_state = ""
        if self.inventory_coordinator is not None:
            source_state = (
                state
                if any(abs(value) > 1e-9 for value in state.shares_by_token.values())
                else cleanup_state
            )
            if cleanup.safe_resume or any(
                abs(value) > 1e-9 for value in source_state.shares_by_token.values()
            ):
                try:
                    decision = await asyncio.to_thread(
                        self.inventory_coordinator.record_state,
                        plan.condition_id,
                        plan.legs[0].token_id,
                        plan.legs[1].token_id,
                        source_state,
                        resolved=market_state.resolved,
                    )
                    if self.ctf_coordinator is not None:
                        await asyncio.to_thread(self.ctf_coordinator.record_for_decision, decision)
                    inventory_state = decision.state
                    if safe_cleanup and not decision.can_resume:
                        action = "KILL_INVENTORY_RESUME_MISMATCH"
                        safe_cleanup = False
                except Exception:
                    action = "KILL_INVENTORY_PERSISTENCE_FAILED"
                    safe_cleanup = False
                if self.merge_executor is not None and inventory_state not in {"", "UNKNOWN"}:
                    try:
                        merged = await asyncio.to_thread(
                            self.merge_executor.execute,
                            decision,
                            stable_snapshots=cleanup.snapshots,
                        )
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
        return CycleResult(action, len(active), canceled, safe_cleanup, scoring, inventory_state)
