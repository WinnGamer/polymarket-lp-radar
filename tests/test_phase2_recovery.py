import pytest

from phase2.reconcile import ReconciliationSnapshot, snapshot_fingerprint
from phase2.recovery import (ClobCancellationAdapter, RecoveryController,
                             RecoveryPolicy, _validate_cancel_response)
from phase2.store import Phase2Store
from phase2.user_ws import UserEvent, UserRiskState, apply_reconciliation, apply_user_event


CONDITION = "0x" + "a" * 64
YES = "1" * 10


def snapshot(*, orders=(), trades=(), positions=(), fetched_at=100.0):
    return ReconciliationSnapshot(
        (CONDITION,), tuple(orders), tuple(trades), tuple(positions), fetched_at)


def order_row(order_id="order-1"):
    return {"id": order_id, "market": CONDITION, "asset_id": YES,
            "side": "BUY", "original_size": "20", "size_matched": "0",
            "price": ".53", "outcome": "YES", "status": "LIVE"}


def order_event(order_id="order-1"):
    return UserEvent("order", CONDITION, {
        **order_row(order_id), "type": "PLACEMENT"})


@pytest.fixture
def store(tmp_path):
    result = Phase2Store(f"sqlite+pysqlite:///{tmp_path / 'recovery.db'}")
    result.create_schema()
    return result


def register_order(store, order_id="order-1"):
    state = UserRiskState()
    event = order_event(order_id)
    apply_user_event(state, event)
    store.record_event(event, state)


class Reconciler:
    def __init__(self, snapshots):
        self.snapshots = list(snapshots)
        self.calls = 0

    async def fetch(self):
        self.calls += 1
        if len(self.snapshots) > 1:
            return self.snapshots.pop(0)
        return self.snapshots[0]


class Canceller:
    def __init__(self):
        self.calls = []

    async def cancel(self, order_ids):
        self.calls.append(set(order_ids))
        return len(order_ids)


@pytest.mark.asyncio
async def test_unknown_open_order_fails_without_canceling(store):
    reconciler = Reconciler((snapshot(orders=(order_row("manual-order"),)),))
    canceller = Canceller()
    result = await RecoveryController(
        reconciler, store, canceller,
        RecoveryPolicy(timeout_sec=1, poll_interval_sec=0),
    ).run(UserRiskState(), (CONDITION,))
    assert result.action == "KILL_RECOVERY_UNKNOWN_ORDERS"
    assert result.safe_resume is False
    assert canceller.calls == []


@pytest.mark.asyncio
async def test_known_order_is_canceled_then_waits_for_settlement_and_stability(store):
    register_order(store)
    pending = {"id": "trade-1", "market": CONDITION, "status": "MATCHED"}
    clean = snapshot()
    reconciler = Reconciler((
        snapshot(orders=(order_row(),)),
        snapshot(trades=(pending,), fetched_at=101),
        clean,
        clean,
    ))
    canceller = Canceller()
    state = UserRiskState()
    result = await RecoveryController(
        reconciler, store, canceller,
        RecoveryPolicy(timeout_sec=1, poll_interval_sec=0),
    ).run(state, (CONDITION,))
    assert result.action == "HOLD"
    assert result.safe_resume is True
    assert result.snapshots == 4
    assert result.cancel_attempts == 1
    assert canceller.calls == [{"order-1"}]


@pytest.mark.asyncio
async def test_partial_cancellation_is_retried_from_next_snapshot(store):
    register_order(store)
    open_snapshot = snapshot(orders=(order_row(),))
    reconciler = Reconciler((open_snapshot, open_snapshot, snapshot(), snapshot()))
    canceller = Canceller()
    result = await RecoveryController(
        reconciler, store, canceller,
        RecoveryPolicy(timeout_sec=1, poll_interval_sec=0),
    ).run(UserRiskState(), (CONDITION,))
    assert result.safe_resume is True
    assert result.cancel_attempts == 2
    assert result.canceled_requested == 2


@pytest.mark.asyncio
async def test_recovery_requires_two_snapshots_in_current_run(store):
    clean = snapshot()
    state = UserRiskState()
    action = apply_reconciliation(state, clean)
    digest = snapshot_fingerprint(clean)
    store.record_reconciliation(clean, state, action, digest)
    store.record_reconciliation(clean, state, action, digest)

    reconciler = Reconciler((clean, clean))
    result = await RecoveryController(
        reconciler, store, policy=RecoveryPolicy(
            timeout_sec=1, poll_interval_sec=0),
    ).run(UserRiskState(), (CONDITION,))
    assert result.safe_resume is True
    assert reconciler.calls == 2


@pytest.mark.asyncio
async def test_position_blocks_automatic_resume(store):
    position = {"conditionId": CONDITION, "asset": YES, "size": 1,
                "initialValue": .53, "outcome": "YES"}
    result = await RecoveryController(
        Reconciler((snapshot(positions=(position,)),)), store,
        policy=RecoveryPolicy(timeout_sec=1, poll_interval_sec=0),
    ).run(UserRiskState(), (CONDITION,))
    assert result.action == "PULL_RECONCILED_POSITION"
    assert result.safe_resume is False
    assert result.snapshots == 2


@pytest.mark.asyncio
async def test_position_must_be_identical_twice_in_current_run(store):
    one = {"conditionId": CONDITION, "asset": YES, "size": 1,
           "initialValue": .53, "outcome": "YES"}
    two = {**one, "size": 2, "initialValue": 1.06}
    reconciler = Reconciler((
        snapshot(positions=(one,), fetched_at=100),
        snapshot(positions=(two,), fetched_at=101),
        snapshot(positions=(two,), fetched_at=102),
    ))
    state = UserRiskState()
    result = await RecoveryController(
        reconciler, store,
        policy=RecoveryPolicy(timeout_sec=1, poll_interval_sec=0),
    ).run(state, (CONDITION,))
    assert result.action == "PULL_RECONCILED_POSITION"
    assert result.snapshots == 3
    assert state.shares_by_token == {YES: 2}


@pytest.mark.asyncio
async def test_new_confirmed_trade_blocks_resume_even_before_position_api_updates(store):
    confirmed = {"id": "new-trade", "market": CONDITION,
                 "status": "CONFIRMED"}
    result = await RecoveryController(
        Reconciler((snapshot(trades=(confirmed,)),)), store,
        policy=RecoveryPolicy(timeout_sec=1, poll_interval_sec=0),
    ).run(UserRiskState(), (CONDITION,))
    assert result.action == "PULL_RECOVERY_NEW_CONFIRMED_TRADE"
    assert result.safe_resume is False


@pytest.mark.asyncio
async def test_restart_after_missed_confirmed_trade_converges_to_inventory(store):
    confirmed = {"id": "new-trade", "market": CONDITION,
                 "status": "CONFIRMED"}
    position = {"conditionId": CONDITION, "asset": YES, "size": 4,
                "initialValue": 2.12, "outcome": "YES"}
    observed = snapshot(trades=(confirmed,), positions=(position,))

    first = UserRiskState()
    stopped = await RecoveryController(
        Reconciler((observed,)), store,
        policy=RecoveryPolicy(timeout_sec=1, poll_interval_sec=0),
    ).run(first, (CONDITION,))
    assert stopped.action == "PULL_RECOVERY_NEW_CONFIRMED_TRADE"

    restarted = UserRiskState()
    store.hydrate_state(restarted, (CONDITION,))
    assert "new-trade" in restarted.applied_trades
    assert restarted.shares_by_token == {YES: 4}
    converged = await RecoveryController(
        Reconciler((observed, observed)), store,
        policy=RecoveryPolicy(timeout_sec=1, poll_interval_sec=0),
    ).run(restarted, (CONDITION,))
    assert converged.action == "PULL_RECONCILED_POSITION"
    assert converged.safe_resume is False
    assert converged.snapshots == 2
    assert restarted.shares_by_token == {YES: 4}


@pytest.mark.asyncio
async def test_recovery_times_out_when_known_order_never_disappears(store):
    register_order(store)
    result = await RecoveryController(
        Reconciler((snapshot(orders=(order_row(),)),)), store, Canceller(),
        RecoveryPolicy(timeout_sec=.02, poll_interval_sec=.005),
    ).run(UserRiskState(), (CONDITION,))
    assert result.action == "KILL_RECOVERY_TIMEOUT"
    assert result.safe_resume is False
    assert result.cancel_attempts >= 1


def test_cancel_response_must_stay_inside_requested_scope():
    _validate_cancel_response(
        {"canceled": ["a"], "not_canceled": {"b": "already canceled"}},
        {"a", "b"})
    with pytest.raises(RuntimeError, match="escaped request scope"):
        _validate_cancel_response(
            {"canceled": ["other"], "not_canceled": {}}, {"a"})


@pytest.mark.asyncio
async def test_cancellation_adapter_chunks_at_exchange_limit():
    class Client:
        def __init__(self):
            self.calls = []

        def cancel_orders(self, batch):
            self.calls.append(batch)
            return {"canceled": batch, "not_canceled": {}}

    client = Client()
    requested = {f"order-{index}" for index in range(5)}
    count = await ClobCancellationAdapter(client, max_batch=2).cancel(requested)
    assert count == 5
    assert [len(batch) for batch in client.calls] == [2, 2, 1]
