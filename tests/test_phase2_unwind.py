from types import SimpleNamespace

import pytest

from phase2.inventory import analyze_inventory_values
from phase2.recovery import RecoveryResult
from phase2.unwind import (UNWIND_CONFIRMATION, OwnerUnwindCycle,
                           UnwindPolicy, build_unwind_plan,
                           validate_onchain_unwind, validate_unwind_post)


CONDITION = "0x" + "a" * 64
YES = "1"
NO = "2"


def market(min_size=20):
    return {
        "condition_id": CONDITION,
        "active": True, "closed": False, "accepting_orders": True,
        "neg_risk": True,
        "tokens": [{"token_id": YES, "outcome": "Yes"},
                   {"token_id": NO, "outcome": "No"}],
        "rewards": {"min_size": min_size},
    }


def book():
    return {
        "neg_risk": True, "tick_size": "0.01",
        "bids": [{"price": ".50", "size": "20"}],
        "asks": [{"price": ".54", "size": "20"}],
    }


def one_sided(shares=20, cost=10.6):
    return analyze_inventory_values(CONDITION, shares, 0, cost)


def test_one_sided_plan_is_sell_only_and_loss_capped():
    plan = build_unwind_plan(
        one_sided(), yes_token_id=YES, no_token_id=NO,
        market=market(), book=book(), expected_neg_risk=True,
        stable_snapshots=2, confirmation=UNWIND_CONFIRMATION,
        policy=UnwindPolicy(max_loss_usd=0),
    )
    assert plan.side == "SELL"
    assert plan.token_id == YES
    assert plan.price == .54
    assert plan.size == 20
    assert plan.maximum_realized_loss_usd == 0


def test_unwind_rejects_small_lossy_or_non_one_sided_inventory():
    with pytest.raises(RuntimeError, match="minimum"):
        build_unwind_plan(
            one_sided(5, 2.5), yes_token_id=YES, no_token_id=NO,
            market=market(), book=book(), expected_neg_risk=True,
            stable_snapshots=2, confirmation=UNWIND_CONFIRMATION)
    with pytest.raises(RuntimeError, match="loss"):
        build_unwind_plan(
            one_sided(20, 14), yes_token_id=YES, no_token_id=NO,
            market=market(), book=book(), expected_neg_risk=True,
            stable_snapshots=2, confirmation=UNWIND_CONFIRMATION,
            policy=UnwindPolicy(max_loss_usd=1))
    paired = analyze_inventory_values(CONDITION, 20, 20, 20)
    with pytest.raises(RuntimeError, match="one-sided"):
        build_unwind_plan(
            paired, yes_token_id=YES, no_token_id=NO,
            market=market(), book=book(), expected_neg_risk=True,
            stable_snapshots=2, confirmation=UNWIND_CONFIRMATION)


def test_unwind_requires_stability_confirmation_and_identity():
    kwargs = dict(
        decision=one_sided(), yes_token_id=YES, no_token_id=NO,
        market=market(), book=book(), expected_neg_risk=True,
        confirmation=UNWIND_CONFIRMATION)
    with pytest.raises(RuntimeError, match="not stable"):
        build_unwind_plan(**kwargs, stable_snapshots=1)
    with pytest.raises(ValueError, match="confirmation"):
        build_unwind_plan(**{**kwargs, "confirmation": ""}, stable_snapshots=2)
    wrong = market(); wrong["tokens"][0]["token_id"] = "other"
    with pytest.raises(RuntimeError, match="identity"):
        build_unwind_plan(**{**kwargs, "market": wrong}, stable_snapshots=2)
    with pytest.raises(ValueError, match="loss cap"):
        UnwindPolicy(max_loss_usd=float("nan")).validate()


def test_unwind_acknowledgement_must_match_signed_hash():
    prepared = {"order_id": "hash"}
    assert validate_unwind_post(
        prepared, {"success": True, "status": "live", "orderID": "hash"}
    ) == "hash"
    with pytest.raises(RuntimeError, match="acknowledged"):
        validate_unwind_post(
            prepared, {"success": True, "status": "live", "orderID": "other"})


def test_onchain_inventory_must_exactly_match_sell_plan():
    plan = build_unwind_plan(
        one_sided(), yes_token_id=YES, no_token_id=NO,
        market=market(), book=book(), expected_neg_risk=True,
        stable_snapshots=2, confirmation=UNWIND_CONFIRMATION)
    validate_onchain_unwind(
        plan, SimpleNamespace(yes_raw=20_000_000, no_raw=0))
    with pytest.raises(RuntimeError, match="on-chain"):
        validate_onchain_unwind(
            plan, SimpleNamespace(yes_raw=19_000_000, no_raw=0))


class Store:
    def __init__(self):
        self.events = []

    def hydrate_state(self, _state, _scope):
        self.events.append("hydrate")

    def register_signed_intents(self, _condition, intents):
        assert len(intents) == 1 and intents[0]["side"] == "SELL"
        self.events.append("intent")

    def mark_post_result(self, _order_id, status):
        assert status == "LIVE"
        self.events.append("live")

    def mark_orders_status(self, _ids, status):
        assert status == "CANCEL_REQUESTED"
        self.events.append("cancel_requested")


class Recovery:
    def __init__(self, cleanup, cleanup_state=None):
        self.calls = 0
        self.cleanup = cleanup
        self.cleanup_state = cleanup_state

    async def run(self, state, _scope):
        self.calls += 1
        if self.calls == 1:
            return RecoveryResult("PULL_RECONCILED_POSITION", False, 2, 0, 0)
        if self.cleanup_state:
            state.shares_by_token = {YES: self.cleanup_state}
        return self.cleanup


class Coordinator:
    def __init__(self):
        self.calls = 0

    def record_state(self, *_args):
        self.calls += 1
        return one_sided(20 if self.calls == 1 else 19,
                         10.6 if self.calls == 1 else 10.07)


class Gateway:
    def __init__(self, error=None):
        self.error = error

    def prepare(self, _plan):
        return {"order_id": "hash", "token_id": YES, "outcome": "YES",
                "side": "SELL", "price": .54, "size": 20,
                "signed": object()}

    def post(self, _prepared):
        if self.error:
            raise self.error
        return {"success": True, "status": "live", "orderID": "hash"}


class Reconciler:
    def __init__(self, rows):
        self.rows = list(rows)

    async def fetch(self):
        if len(self.rows) > 1:
            return self.rows.pop(0)
        return self.rows[0]


class Canceller:
    def __init__(self):
        self.calls = 0

    async def cancel(self, ids):
        assert ids == {"hash"}
        self.calls += 1
        return 1


class Heartbeat:
    def post_heartbeat(self, _heartbeat_id):
        return {"heartbeat_id": "hb"}


class InventorySource:
    def snapshot(self):
        return SimpleNamespace(yes_raw=20_000_000, no_raw=0)


def source(_decision, stable_snapshots):
    assert stable_snapshots == 2
    return SimpleNamespace(outcome="YES", size=20)


@pytest.mark.asyncio
async def test_unwind_cycle_times_out_cancels_and_recovers_flat():
    open_row = SimpleNamespace(orders=({"id": "hash", "size_matched": 0},),
                               trades=())
    recovery = Recovery(RecoveryResult("HOLD", True, 2, 0, 0))
    result = await OwnerUnwindCycle(
        store=Store(), recovery=recovery,
        reconciler=Reconciler((open_row,)), canceller=Canceller(),
        heartbeat_client=Heartbeat(), gateway=Gateway(),
        inventory_coordinator=Coordinator(), inventory_source=InventorySource(),
        plan_source=source,
        policy=UnwindPolicy(poll_interval_sec=.001,
                            heartbeat_interval_sec=.001),
    ).run(condition_id=CONDITION, yes_token_id=YES, no_token_id=NO,
          hold_sec=.01)
    assert result.action == "HOLD_UNWIND_TIMEOUT"
    assert result.posted == 1 and result.canceled_requested == 1
    assert result.safe_cleanup is True and result.inventory_state == "FLAT"


@pytest.mark.asyncio
async def test_partial_fill_pulls_and_preserves_owner_review_inventory():
    partial = SimpleNamespace(
        orders=({"id": "hash", "size_matched": 1},), trades=())
    recovery = Recovery(
        RecoveryResult("PULL_RECONCILED_POSITION", False, 2, 0, 0),
        cleanup_state=19)
    result = await OwnerUnwindCycle(
        store=Store(), recovery=recovery,
        reconciler=Reconciler((partial,)), canceller=Canceller(),
        heartbeat_client=Heartbeat(), gateway=Gateway(),
        inventory_coordinator=Coordinator(), inventory_source=InventorySource(),
        plan_source=source,
        policy=UnwindPolicy(poll_interval_sec=.001,
                            heartbeat_interval_sec=.001),
    ).run(condition_id=CONDITION, yes_token_id=YES, no_token_id=NO,
          hold_sec=.1)
    assert result.action == "PULL_UNWIND_POSSIBLE_FILL"
    assert result.safe_cleanup is False
    assert result.inventory_state == "ONE_SIDED_YES"


@pytest.mark.asyncio
async def test_ambiguous_post_cancels_deterministic_hash():
    recovery = Recovery(RecoveryResult("HOLD", True, 2, 0, 0))
    canceller = Canceller()
    result = await OwnerUnwindCycle(
        store=Store(), recovery=recovery,
        reconciler=Reconciler((SimpleNamespace(orders=(), trades=()),)),
        canceller=canceller, heartbeat_client=Heartbeat(),
        gateway=Gateway(OSError("connection dropped")),
        inventory_coordinator=Coordinator(), inventory_source=InventorySource(),
        plan_source=source,
    ).run(condition_id=CONDITION, yes_token_id=YES, no_token_id=NO,
          hold_sec=.1)
    assert result.action == "KILL_UNWIND_POST_AMBIGUOUS"
    assert result.posted == 0 and result.canceled_requested == 1
    assert result.safe_cleanup is True
    assert canceller.calls == 1
