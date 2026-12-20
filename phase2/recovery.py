"""Controlled cancel, settlement, and stable-snapshot recovery for Phase 2."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, fields
from typing import Any

from .reconcile import snapshot_fingerprint
from .user_ws import (TERMINAL_TRADE_STATUSES, UserRiskState,
                      _trade_status, apply_reconciliation)


RECOVERY_CANCEL_CONFIRMATION = "I_ACCEPT_ORDER_CANCELLATION"


@dataclass(frozen=True)
class RecoveryPolicy:
    timeout_sec: float = 60.0
    poll_interval_sec: float = 2.0
    max_cancel_batch: int = 1000

    def validate(self) -> None:
        if self.timeout_sec <= 0 or self.poll_interval_sec < 0:
            raise ValueError("invalid recovery timing")
        if not 1 <= self.max_cancel_batch <= 1000:
            raise ValueError("max_cancel_batch must be in [1,1000]")


@dataclass(frozen=True)
class RecoveryResult:
    action: str
    safe_resume: bool
    snapshots: int
    cancel_attempts: int
    canceled_requested: int
    snapshot: Any | None = None


class ClobCancellationAdapter:
    """Cancellation-only adapter; it has no order creation methods."""

    def __init__(self, client: Any, max_batch: int = 1000):
        if not 1 <= max_batch <= 1000:
            raise ValueError("max_batch must be in [1,1000]")
        self.client = client
        self.max_batch = max_batch

    async def cancel(self, order_ids: set[str]) -> int:
        ordered = sorted(order_ids)
        requested = 0
        for offset in range(0, len(ordered), self.max_batch):
            batch = ordered[offset:offset + self.max_batch]
            response = await asyncio.to_thread(self.client.cancel_orders, batch)
            _validate_cancel_response(response, set(batch))
            requested += len(batch)
        return requested


class RecoveryController:
    def __init__(self, reconciler: Any, store: Any,
                 canceller: ClobCancellationAdapter | None = None,
                 policy: RecoveryPolicy | None = None):
        self.reconciler = reconciler
        self.store = store
        self.canceller = canceller
        self.policy = policy or RecoveryPolicy()
        self.policy.validate()

    async def run(self, state: UserRiskState,
                  condition_ids: tuple[str, ...]) -> RecoveryResult:
        log = logging.getLogger("lpradar.recovery")
        log.info("recovery_started")
        try:
            result = await self._reconcile(state, condition_ids)
        except Exception:
            log.exception("recovery_failed")
            raise
        log.info("recovery_completed" if result.safe_resume else "recovery_blocked",
                 extra={"action": result.action, "snapshots": result.snapshots, "attempts": result.cancel_attempts,
                        "canceled": result.canceled_requested})
        return result

    async def _reconcile(self, state: UserRiskState,
                         condition_ids: tuple[str, ...]) -> RecoveryResult:
        deadline = time.monotonic() + self.policy.timeout_sec
        known = await asyncio.to_thread(self.store.known_order_ids, condition_ids)
        known_applied_trades = set(state.applied_trades)
        snapshots = cancel_attempts = canceled_requested = 0
        last_clean_digest = ""
        clean_streak = 0

        while time.monotonic() < deadline:
            snapshot = await self.reconciler.fetch()
            snapshots += 1
            open_ids = {str(row.get("id") or "") for row in snapshot.orders}
            if "" in open_ids:
                return await self._stop(
                    state, snapshot, "KILL_RECOVERY_MALFORMED_ORDER",
                    snapshots, cancel_attempts, canceled_requested)
            unknown = open_ids - known
            if unknown:
                return await self._stop(
                    state, snapshot, "KILL_RECOVERY_UNKNOWN_ORDERS",
                    snapshots, cancel_attempts, canceled_requested)
            if open_ids:
                last_clean_digest = ""
                clean_streak = 0
                if self.canceller is None:
                    return await self._stop(
                        state, snapshot, "KILL_RECOVERY_CANCEL_REQUIRED",
                        snapshots, cancel_attempts, canceled_requested)
                canceled_requested += await self.canceller.cancel(open_ids)
                cancel_attempts += 1
                await self._record_wait(state, snapshot, "RECOVERY_WAIT_ORDERS")
                await self._pause(deadline)
                continue

            pending = [row for row in snapshot.trades
                       if _trade_status(row.get("status"))
                       not in TERMINAL_TRADE_STATUSES]
            if pending:
                last_clean_digest = ""
                clean_streak = 0
                await self._record_wait(state, snapshot, "RECOVERY_WAIT_SETTLEMENT")
                await self._pause(deadline)
                continue

            new_confirmed = {
                str(row.get("id") or "") for row in snapshot.trades
                if _trade_status(row.get("status")) == "CONFIRMED"
            } - known_applied_trades
            if new_confirmed:
                return await self._stop(
                    state, snapshot, "PULL_RECOVERY_NEW_CONFIRMED_TRADE",
                    snapshots, cancel_attempts, canceled_requested)

            candidate = UserRiskState()
            await asyncio.to_thread(
                self.store.hydrate_state, candidate, condition_ids)
            action = apply_reconciliation(candidate, snapshot)
            digest = snapshot_fingerprint(snapshot)
            clean_streak = clean_streak + 1 if digest == last_clean_digest else 1
            last_clean_digest = digest
            safe_resume = await asyncio.to_thread(
                self.store.record_reconciliation, snapshot, candidate, action,
                digest)
            if action == "PULL_RECONCILED_POSITION":
                if clean_streak >= 2:
                    _copy_state(candidate, state)
                    return RecoveryResult(action, False, snapshots,
                                          cancel_attempts, canceled_requested,
                                          snapshot)
                await self._pause(deadline)
                continue
            if action != "HOLD":
                _copy_state(candidate, state)
                return RecoveryResult(action, False, snapshots, cancel_attempts,
                                      canceled_requested, snapshot)
            if safe_resume and clean_streak >= 2:
                _copy_state(candidate, state)
                return RecoveryResult("HOLD", True, snapshots, cancel_attempts,
                                      canceled_requested, snapshot)
            await self._pause(deadline)

        state.action = "KILL_RECOVERY_TIMEOUT"
        return RecoveryResult(state.action, False, snapshots, cancel_attempts,
                              canceled_requested, None)

    async def _record_wait(self, state: UserRiskState, snapshot: Any,
                           action: str) -> None:
        await asyncio.to_thread(
            self.store.record_reconciliation, snapshot, state, action,
            snapshot_fingerprint(snapshot))

    async def _stop(self, state: UserRiskState, snapshot: Any, action: str,
                    snapshots: int, cancel_attempts: int,
                    canceled_requested: int) -> RecoveryResult:
        state.action = action
        await self._record_wait(state, snapshot, action)
        return RecoveryResult(action, False, snapshots, cancel_attempts,
                              canceled_requested, snapshot)

    async def _pause(self, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining > 0:
            await asyncio.sleep(min(self.policy.poll_interval_sec, remaining))


def _validate_cancel_response(response: Any, requested: set[str]) -> None:
    if not isinstance(response, dict):
        raise RuntimeError("fail-closed: malformed cancellation response")
    canceled = response.get("canceled")
    not_canceled = response.get("not_canceled")
    if not isinstance(canceled, list) or not isinstance(not_canceled, dict):
        raise RuntimeError("fail-closed: malformed cancellation response")
    if any(str(order_id) not in requested for order_id in canceled):
        raise RuntimeError("fail-closed: cancellation response escaped request scope")
    if any(str(order_id) not in requested for order_id in not_canceled):
        raise RuntimeError("fail-closed: cancellation response escaped request scope")


def _copy_state(source: UserRiskState, target: UserRiskState) -> None:
    for item in fields(UserRiskState):
        setattr(target, item.name, getattr(source, item.name))
