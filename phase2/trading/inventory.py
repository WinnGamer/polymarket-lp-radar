"""Inventory reconciliation before a merge."""

from __future__ import annotations

import asyncio
from typing import Any

from ..quoter import (
    QuotePlan,
)
from ..user_ws import (
    UserRiskState,
)
from .models import InventoryGateResult


class OwnerInventoryGate:
    """Reconcile and optionally merge inventory without an order-posting API."""

    def __init__(
        self,
        *,
        store: Any,
        recovery: Any,
        inventory_coordinator: Any,
        ctf_coordinator: Any,
        merge_executor: Any,
    ):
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
            return InventoryGateResult("HOLD_INVENTORY_FLAT", True, recovery.snapshots, "FLAT")
        if recovery.action != "PULL_RECONCILED_POSITION":
            return InventoryGateResult(
                recovery.action, False, recovery.snapshots, "PENDING_RECONCILIATION"
            )
        try:
            decision = await asyncio.to_thread(
                self.inventory_coordinator.record_state,
                plan.condition_id,
                plan.legs[0].token_id,
                plan.legs[1].token_id,
                state,
            )
            await asyncio.to_thread(self.ctf_coordinator.record_for_decision, decision)
        except Exception:
            return InventoryGateResult(
                "KILL_INVENTORY_PERSISTENCE_FAILED", False, recovery.snapshots, "UNKNOWN"
            )
        try:
            merged = await asyncio.to_thread(
                self.merge_executor.execute, decision, stable_snapshots=recovery.snapshots
            )
        except Exception:
            return InventoryGateResult(
                "KILL_INVENTORY_MERGE_FAILED", False, recovery.snapshots, decision.state
            )
        if merged is not None:
            return InventoryGateResult(
                "PULL_MERGE_CONFIRMED_RECONCILE",
                False,
                recovery.snapshots,
                "FLAT_PENDING_RECONCILIATION",
                True,
            )
        return InventoryGateResult(
            f"PULL_{decision.action}", False, recovery.snapshots, decision.state
        )
