"""Post-only exits for confirmed bot inventory."""

from __future__ import annotations

import asyncio
import time
from typing import Any

from ..quoter import (
    QuotePlan,
)
from ..user_ws import (
    UserEvent,
    UserRiskState,
    _fill_records,
    _trade_status,
)
from .execution import _safe_exception_label, _validate_live_post_results
from .heartbeat import maintain_heartbeat


class ExitManager:
    """Handle confirmed farm fills using the same gateway and ledger as the cycle."""

    def __init__(
        self,
        gateway: Any,
        store: Any,
        recovery: Any,
        canceller: Any,
        heartbeat_client: Any,
        heartbeat_interval: float,
        break_even_exit_hold_sec: float,
    ):
        self.gateway = gateway
        self.store = store
        self.recovery = recovery
        self.canceller = canceller
        self.heartbeat_client = heartbeat_client
        self.heartbeat_interval = heartbeat_interval
        self.break_even_exit_hold_sec = break_even_exit_hold_sec

    @staticmethod
    def confirmed_owned_buy_fills(
        snapshot: Any,
        state: UserRiskState,
        order_ids: set[str],
        *,
        baseline_positions: dict[str, float] | None = None,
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
                if key not in seen and fill.order_id in order_ids and fill.side == "BUY":
                    seen.add(key)
                    result.append(fill)
        if not result or baseline_positions is None:
            return tuple(result)

        current_positions = {
            str(row.get("asset") or ""): float(row.get("size") or 0) for row in snapshot.positions
        }
        required_by_token: dict[str, float] = {}
        for fill in result:
            required_by_token[fill.token_id] = required_by_token.get(fill.token_id, 0) + fill.size
        for token_id, required in required_by_token.items():
            delta = current_positions.get(token_id, 0) - baseline_positions.get(token_id, 0)
            if delta + 1e-9 < required:
                return ()
        return tuple(result)

    async def _hold_break_even_exit(
        self, exit_ids: set[str], condition_ids: tuple[str, ...]
    ) -> tuple[str, int]:
        """Keep a bounded exact-price exit alive until filled or its safe timeout.

        This deliberately never reprices below the confirmed buy price.  If the
        price cannot be recovered, the order is cancelled and the inventory is
        left visible for the owner rather than silently accepting a loss.
        """
        stop = asyncio.Event()
        task = asyncio.create_task(
            maintain_heartbeat(self.heartbeat_client, self.heartbeat_interval, stop),
            name="owner-break-even-exit-heartbeat",
        )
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
                    sells = [
                        fill
                        for row in snapshot.trades
                        if _trade_status(row.get("status")) == "CONFIRMED"
                        for fill in _fill_records(
                            UserEvent("trade", str(row.get("market") or ""), row), state
                        )
                        if fill.order_id in exit_ids and fill.side == "SELL"
                    ]
                    sold_ids = {fill.order_id for fill in sells}
                    if not (exit_ids & open_ids) and sold_ids == exit_ids:
                        return "PULL_BREAK_EVEN_EXIT_FILLED", 0
                    remaining = exit_ids & open_ids
                    canceled = await self.canceller.cancel(remaining) if remaining else 0
                    if remaining:
                        await asyncio.to_thread(
                            self.store.mark_orders_status, remaining, "CANCEL_REQUESTED"
                        )
                    return "KILL_BREAK_EVEN_EXIT_UNVERIFIED", canceled
                await asyncio.sleep(min(2.0, max(deadline - time.monotonic(), 0.0)))
            canceled = await self.canceller.cancel(exit_ids)
            await asyncio.to_thread(self.store.mark_orders_status, exit_ids, "CANCEL_REQUESTED")
            return "PULL_BREAK_EVEN_EXIT_TIMEOUT", canceled
        except Exception as exc:
            try:
                canceled = await self.canceller.cancel(exit_ids)
                await asyncio.to_thread(self.store.mark_orders_status, exit_ids, "CANCEL_REQUESTED")
            except Exception:
                canceled = 0
            return f"KILL_BREAK_EVEN_EXIT_FAILED:{_safe_exception_label(exc)}", canceled
        finally:
            stop.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def place_break_even_exit(
        self, plan: QuotePlan, ticks: dict[str, float], source_order_ids: set[str], snapshot: Any
    ) -> tuple[str, int]:
        """Post, persist, and hold exact-price exits for confirmed farm fills."""
        state = UserRiskState()
        await asyncio.to_thread(self.store.hydrate_state, state, (plan.condition_id,))
        fills = self.confirmed_owned_buy_fills(snapshot, state, source_order_ids)
        if not fills:
            return "KILL_BREAK_EVEN_EXIT_FILL_UNAVAILABLE", 0
        try:
            prepared = await asyncio.to_thread(self.gateway.prepare_break_even_exit, fills, ticks)
            intents = tuple(
                {key: value for key, value in item.items() if key != "signed"} for item in prepared
            )
            await asyncio.to_thread(self.store.register_signed_intents, plan.condition_id, intents)
            responses = await asyncio.to_thread(self.gateway.post, prepared)
            exit_ids = _validate_live_post_results(prepared, responses, expected=len(prepared))
            for order_id in exit_ids:
                await asyncio.to_thread(self.store.mark_post_result, order_id, "LIVE")
        except Exception as exc:
            return f"KILL_BREAK_EVEN_EXIT_POST_FAILED:{_safe_exception_label(exc)}", 0
        return await self._hold_break_even_exit(exit_ids, (plan.condition_id,))
