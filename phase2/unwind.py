"""Owner-armed maker-only unwind for stable one-sided inventory."""
from __future__ import annotations

import asyncio
import math
import time
from dataclasses import dataclass
from typing import Any

from .ctf import shares_to_raw
from .quoter import (PublicQuoterAPI, QuoterConfig, _tick_aligned,
                     size_cutoff_midpoint)
from .user_ws import TERMINAL_TRADE_STATUSES, UserRiskState, _trade_status


UNWIND_CONFIRMATION = "I_ACCEPT_MAKER_ONLY_INVENTORY_UNWIND"


@dataclass(frozen=True)
class UnwindPolicy:
    max_shares: float = 20.0
    max_loss_usd: float = 1.0
    poll_interval_sec: float = 2.0
    heartbeat_interval_sec: float = 5.0

    def validate(self) -> None:
        if (not math.isfinite(self.max_shares)
                or not 0 < self.max_shares <= 20):
            raise ValueError("unwind share cap must be in (0,20]")
        if (not math.isfinite(self.max_loss_usd)
                or not 0 <= self.max_loss_usd <= 20):
            raise ValueError("unwind loss cap must be in [0,20]")
        if (not math.isfinite(self.poll_interval_sec)
                or not math.isfinite(self.heartbeat_interval_sec)
                or self.poll_interval_sec <= 0
                or self.heartbeat_interval_sec <= 0):
            raise ValueError("unwind monitor intervals must be positive")


@dataclass(frozen=True)
class UnwindPlan:
    condition_id: str
    token_id: str
    outcome: str
    side: str
    price: float
    size: float
    tick: float
    average_cost: float
    maximum_realized_loss_usd: float
    neg_risk: bool


@dataclass(frozen=True)
class UnwindResult:
    action: str
    posted: int
    canceled_requested: int
    safe_cleanup: bool
    inventory_state: str


def build_unwind_plan(decision: Any, *, yes_token_id: str, no_token_id: str,
                      market: dict[str, Any], book: dict[str, Any],
                      expected_neg_risk: bool, stable_snapshots: int,
                      confirmation: str,
                      policy: UnwindPolicy | None = None) -> UnwindPlan:
    """Build one post-only SELL and never acquire a missing outcome."""
    policy = policy or UnwindPolicy()
    policy.validate()
    if confirmation != UNWIND_CONFIRMATION:
        raise ValueError("maker-only unwind requires exact confirmation")
    if stable_snapshots < 2:
        raise RuntimeError("fail-closed: one-sided inventory is not stable")
    if decision.state not in {"ONE_SIDED_YES", "ONE_SIDED_NO"}:
        raise RuntimeError("fail-closed: unwind requires exact one-sided inventory")
    if str(market.get("condition_id") or "") != decision.condition_id:
        raise RuntimeError("fail-closed: unwind market identity mismatch")
    outcome = decision.state.removeprefix("ONE_SIDED_")
    expected_shares = decision.yes_shares if outcome == "YES" else decision.no_shares
    if (decision.action != "OWNER_REVIEW" or decision.paired_shares != 0
            or decision.excess_outcome != outcome
            or abs(decision.excess_shares - expected_shares) > 1e-8):
        raise RuntimeError("fail-closed: inconsistent one-sided decision")
    if market.get("active") is not True or market.get("closed") is not False:
        raise RuntimeError("fail-closed: unwind market is not live")
    if market.get("accepting_orders") is not True:
        raise RuntimeError("fail-closed: unwind market rejects orders")
    if bool(market.get("neg_risk")) != bool(expected_neg_risk):
        raise RuntimeError("fail-closed: unwind neg_risk mismatch")
    tokens = {str(row.get("token_id")): str(row.get("outcome") or "").upper()
              for row in market.get("tokens") or []}
    token_id = yes_token_id if outcome == "YES" else no_token_id
    if tokens.get(token_id) != outcome:
        raise RuntimeError("fail-closed: unwind token identity mismatch")
    min_size = float((market.get("rewards") or {}).get("min_size") or 0)
    size = float(expected_shares)
    if min_size <= 0 or size + 1e-9 < min_size:
        raise RuntimeError("fail-closed: inventory is below minimum order size")
    if size > policy.max_shares + 1e-9:
        raise RuntimeError("fail-closed: unwind size exceeds owner cap")
    if bool(book.get("neg_risk")) != bool(expected_neg_risk):
        raise RuntimeError("fail-closed: unwind book routing mismatch")
    top = size_cutoff_midpoint(book, min_size)
    price = top.ask
    if not _tick_aligned(price, top.tick) or price <= top.bid:
        raise RuntimeError("fail-closed: unwind is not post-only/tick-aligned")
    average_cost = float(decision.net_cost_usd) / size
    maximum_loss = max(0.0, (average_cost - price) * size)
    if maximum_loss > policy.max_loss_usd + 1e-9:
        raise RuntimeError("fail-closed: unwind exceeds realized-loss cap")
    return UnwindPlan(
        decision.condition_id, token_id, outcome, "SELL", price, size, top.tick,
        average_cost, maximum_loss, bool(expected_neg_risk))


class PublicUnwindPlanSource:
    def __init__(self, config: QuoterConfig, *, stable_confirmation: str,
                 policy: UnwindPolicy | None = None,
                 api: PublicQuoterAPI | None = None):
        self.config = config
        self.confirmation = stable_confirmation
        self.policy = policy or UnwindPolicy()
        self.api = api or PublicQuoterAPI()

    def __call__(self, decision: Any, stable_snapshots: int) -> UnwindPlan:
        market, compact, books = self.api.snapshot(self.config)
        if str(compact.get("c") or "") != decision.condition_id:
            raise RuntimeError("fail-closed: unwind compact identity mismatch")
        token_id = (self.config.yes_token_id
                    if decision.state == "ONE_SIDED_YES"
                    else self.config.no_token_id)
        return build_unwind_plan(
            decision, yes_token_id=self.config.yes_token_id,
            no_token_id=self.config.no_token_id, market=market,
            book=books[token_id],
            expected_neg_risk=self.config.expected_neg_risk,
            stable_snapshots=stable_snapshots,
            confirmation=self.confirmation, policy=self.policy)

    def close(self) -> None:
        self.api.close()


class LiveUnwindGateway:
    """Single SELL-only signing/posting surface."""

    def __init__(self, client: Any):
        self.client = client

    def prepare(self, plan: UnwindPlan) -> dict[str, Any]:
        from py_clob_client_v2.clob_types import OrderArgsV2, PartialCreateOrderOptions
        from py_clob_client_v2.order_builder.constants import SELL
        from .trading.execution import signed_order_hash

        signed = self.client.create_order(
            OrderArgsV2(token_id=plan.token_id, price=plan.price,
                        size=plan.size, side=SELL),
            PartialCreateOrderOptions(
                tick_size=str(plan.tick), neg_risk=plan.neg_risk),
        )
        return {
            "order_id": signed_order_hash(self.client, signed, plan.neg_risk),
            "token_id": plan.token_id, "outcome": plan.outcome,
            "side": "SELL", "price": plan.price, "size": plan.size,
            "signed": signed,
        }

    def post(self, prepared: dict[str, Any]) -> dict[str, Any]:
        from py_clob_client_v2.clob_types import OrderType, PostOrdersV2Args

        response = self.client.post_orders([
            PostOrdersV2Args(order=prepared["signed"], orderType=OrderType.GTC)
        ], post_only=True)
        if not isinstance(response, list) or len(response) != 1:
            raise RuntimeError("fail-closed: malformed unwind post response")
        return response[0]


def validate_unwind_post(prepared: dict[str, Any], response: Any) -> str:
    if not isinstance(response, dict):
        raise RuntimeError("fail-closed: malformed unwind acknowledgement")
    order_id = str(response.get("orderID") or "")
    if (response.get("success") is not True
            or str(response.get("status") or "").lower() != "live"
            or order_id != prepared["order_id"]):
        raise RuntimeError("fail-closed: unwind order was not acknowledged live")
    return order_id


def validate_onchain_unwind(plan: UnwindPlan, snapshot: Any) -> None:
    amount = shares_to_raw(plan.size, max_shares=20)
    expected_yes = amount if plan.outcome == "YES" else 0
    expected_no = amount if plan.outcome == "NO" else 0
    if (snapshot.yes_raw != expected_yes or snapshot.no_raw != expected_no):
        raise RuntimeError(
            "fail-closed: on-chain inventory does not match unwind plan")


class OwnerUnwindCycle:
    """Finite REST-monitored unwind; never exposes a BUY operation."""

    def __init__(self, *, store: Any, recovery: Any, reconciler: Any,
                 canceller: Any, heartbeat_client: Any, gateway: Any,
                 inventory_coordinator: Any, inventory_source: Any,
                 plan_source: Any,
                 policy: UnwindPolicy | None = None):
        self.store = store
        self.recovery = recovery
        self.reconciler = reconciler
        self.canceller = canceller
        self.heartbeat_client = heartbeat_client
        self.gateway = gateway
        self.inventory_coordinator = inventory_coordinator
        self.inventory_source = inventory_source
        self.plan_source = plan_source
        self.policy = policy or UnwindPolicy()
        self.policy.validate()

    async def run(self, *, condition_id: str, yes_token_id: str,
                  no_token_id: str, hold_sec: float) -> UnwindResult:
        if hold_sec <= 0:
            raise ValueError("unwind hold_sec must be positive")
        scope = (condition_id,)
        state = UserRiskState()
        await asyncio.to_thread(self.store.hydrate_state, state, scope)
        initial = await self.recovery.run(state, scope)
        if initial.action != "PULL_RECONCILED_POSITION":
            return UnwindResult(initial.action, 0, 0, initial.safe_resume,
                                "FLAT" if initial.safe_resume else "PENDING")
        try:
            decision = await asyncio.to_thread(
                self.inventory_coordinator.record_state, condition_id,
                yes_token_id, no_token_id, state)
            plan = await asyncio.to_thread(
                self.plan_source, decision, initial.snapshots)
            onchain = await asyncio.to_thread(self.inventory_source.snapshot)
            validate_onchain_unwind(plan, onchain)
            prepared = await asyncio.to_thread(self.gateway.prepare, plan)
            await asyncio.to_thread(
                self.store.register_signed_intents, condition_id, (prepared,))
        except Exception:
            return UnwindResult("KILL_UNWIND_PREPARE_FAILED", 0, 0, False,
                                getattr(locals().get("decision"), "state", "UNKNOWN"))

        order_id = prepared["order_id"]
        posted = canceled = 0
        action = "HOLD_UNWIND_TIMEOUT"
        try:
            try:
                response = await asyncio.to_thread(self.gateway.post, prepared)
                validate_unwind_post(prepared, response)
                await asyncio.to_thread(
                    self.store.mark_post_result, order_id, "LIVE")
                posted = 1
            except Exception:
                action = "KILL_UNWIND_POST_AMBIGUOUS"
                return await self._cleanup(
                    action, posted, {order_id}, scope, decision.state,
                    yes_token_id, no_token_id)

            deadline = time.monotonic() + hold_sec
            heartbeat_id = ""
            next_heartbeat = 0.0
            absent_streak = 0
            while time.monotonic() < deadline:
                now = time.monotonic()
                if now >= next_heartbeat:
                    response = await asyncio.to_thread(
                        self.heartbeat_client.post_heartbeat, heartbeat_id)
                    heartbeat_id = (str(response.get("heartbeat_id") or "")
                                    if isinstance(response, dict) else "")
                    if not heartbeat_id:
                        action = "KILL_UNWIND_HEARTBEAT"
                        break
                    next_heartbeat = now + self.policy.heartbeat_interval_sec
                snapshot = await self.reconciler.fetch()
                open_rows = {str(row.get("id") or ""): row
                             for row in snapshot.orders}
                if set(open_rows) - {order_id}:
                    action = "KILL_UNWIND_UNKNOWN_ORDER"
                    break
                row = open_rows.get(order_id)
                absent_streak = absent_streak + 1 if row is None else 0
                if (absent_streak >= 2
                        or (row is not None
                            and float(row.get("size_matched") or 0) > 0)
                        or any(_trade_status(trade.get("status"))
                               not in TERMINAL_TRADE_STATUSES
                               for trade in snapshot.trades)):
                    action = "PULL_UNWIND_POSSIBLE_FILL"
                    break
                await asyncio.sleep(min(
                    self.policy.poll_interval_sec,
                    max(0.0, deadline - time.monotonic())))
            return await self._cleanup(
                action, posted, {order_id}, scope, decision.state,
                yes_token_id, no_token_id)
        except Exception:
            return await self._cleanup(
                "KILL_UNWIND_MONITOR_FAILED", posted, {order_id}, scope,
                decision.state, yes_token_id, no_token_id)

    async def _cleanup(self, action: str, posted: int, order_ids: set[str],
                       scope: tuple[str, ...], prior_state: str,
                       yes_token_id: str, no_token_id: str) -> UnwindResult:
        canceled = 0
        try:
            canceled = await self.canceller.cancel(order_ids)
            await asyncio.to_thread(
                self.store.mark_orders_status, order_ids, "CANCEL_REQUESTED")
        except Exception:
            return UnwindResult("KILL_UNWIND_CANCEL_FAILED", posted, canceled,
                                False, prior_state)
        state = UserRiskState()
        await asyncio.to_thread(self.store.hydrate_state, state, scope)
        recovered = await self.recovery.run(state, scope)
        if recovered.safe_resume:
            return UnwindResult(action, posted, canceled, True, "FLAT")
        if recovered.action == "PULL_RECONCILED_POSITION":
            try:
                decision = await asyncio.to_thread(
                    self.inventory_coordinator.record_state, scope[0],
                    yes_token_id, no_token_id, state)
                inventory_state = decision.state
            except Exception:
                inventory_state = "UNKNOWN"
            return UnwindResult(action, posted, canceled, False,
                                inventory_state)
        return UnwindResult(recovered.action, posted, canceled, False,
                            "PENDING_RECONCILIATION")
