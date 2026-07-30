import pytest
from sqlalchemy import func, select

from phase2.reconcile import ReconciliationSnapshot, snapshot_fingerprint
from phase2.store import (Phase2Store, checkpoints, fills, orders, positions, trades)
from phase2.user_ws import (UserEvent, UserRiskState, apply_user_event,
                            apply_reconciliation)


CONDITION = "0x" + "a" * 64
YES = "1" * 10


def order_event():
    return UserEvent("order", CONDITION, {
        "id": "order-1", "market": CONDITION, "asset_id": YES,
        "side": "BUY", "original_size": "20", "size_matched": "0",
        "price": ".53", "outcome": "YES", "type": "PLACEMENT",
        "status": "LIVE"})


def trade_event(status="CONFIRMED", trade_id="trade-1"):
    return UserEvent("trade", CONDITION, {
        "id": trade_id, "market": CONDITION, "asset_id": YES,
        "status": status, "trader_side": "MAKER",
        "maker_orders": [{"order_id": "order-1", "asset_id": YES,
                          "matched_amount": "5", "price": ".53",
                          "outcome": "YES", "side": "BUY"}]})


def snapshot(*, positions_rows=()):
    return ReconciliationSnapshot(
        (CONDITION,), (), (), tuple(positions_rows), 100.0)


@pytest.fixture
def store(tmp_path):
    result = Phase2Store(f"sqlite+pysqlite:///{tmp_path / 'phase2.db'}")
    result.create_schema()
    return result


def test_event_ledger_survives_restart_and_confirmed_is_idempotent(store):
    state = UserRiskState()
    order = order_event()
    apply_user_event(state, order)
    store.record_event(order, state)
    trade = trade_event()
    apply_user_event(state, trade, now=100)
    store.record_event(trade, state)
    store.record_event(trade, state)

    restored = UserRiskState()
    store.hydrate_state(restored, (CONDITION,))
    assert store.known_order_ids((CONDITION,)) == {"order-1"}
    assert restored.applied_trades == {"trade-1"}
    assert restored.shares_by_token == {YES: 5}
    assert restored.cost_by_token[YES] == pytest.approx(2.65)
    with store.engine.begin() as conn:
        assert conn.execute(select(func.count()).select_from(fills)).scalar_one() == 1


def test_confirmed_fills_since_excludes_pending_trade(store):
    state = UserRiskState()
    order = order_event()
    apply_user_event(state, order)
    store.record_event(order, state)

    pending = trade_event(status="MATCHED", trade_id="pending")
    apply_user_event(state, pending, now=100)
    store.record_event(pending, state)
    assert store.confirmed_fills_since(CONDITION, 1) == []

    confirmed = trade_event(status="CONFIRMED", trade_id="confirmed")
    apply_user_event(state, confirmed, now=101)
    store.record_event(confirmed, state)
    rows = store.confirmed_fills_since(CONDITION, 1)
    assert [(row["trade_id"], row["side"], float(row["size"])) for row in rows] == [
        ("confirmed", "BUY", 5.0)
    ]


def test_failed_event_transaction_rolls_back_completely(store, monkeypatch):
    state = UserRiskState()
    order = order_event()
    apply_user_event(state, order)
    store.record_event(order, state)
    trade = trade_event()
    apply_user_event(state, trade, now=100)

    def fail(*_args, **_kwargs):
        raise RuntimeError("disk failure")

    monkeypatch.setattr(store, "_upsert_position_from_state", fail)
    with pytest.raises(RuntimeError, match="disk failure"):
        store.record_event(trade, state)
    with store.engine.begin() as conn:
        assert conn.execute(select(func.count()).select_from(trades)).scalar_one() == 0
        assert conn.execute(select(func.count()).select_from(fills)).scalar_one() == 0


def test_two_identical_clean_snapshots_enable_resume(store):
    state = UserRiskState()
    snap = snapshot()
    action = apply_reconciliation(state, snap)
    digest = snapshot_fingerprint(snap)
    assert store.record_reconciliation(snap, state, action, digest) is False
    assert store.record_reconciliation(snap, state, action, digest) is True
    with store.engine.begin() as conn:
        checkpoint = conn.execute(select(checkpoints)).mappings().one()
    assert checkpoint["stable_count"] == 2
    assert checkpoint["safe_resume"] is True


def test_changed_snapshot_resets_stability_and_replaces_positions(store):
    state = UserRiskState()
    clean = snapshot()
    digest = snapshot_fingerprint(clean)
    action = apply_reconciliation(state, clean)
    store.record_reconciliation(clean, state, action, digest)
    store.record_reconciliation(clean, state, action, digest)

    changed = snapshot(positions_rows=({
        "conditionId": CONDITION, "asset": YES, "size": 2,
        "avgPrice": .5, "initialValue": 1, "outcome": "YES"},))
    action = apply_reconciliation(state, changed)
    assert store.record_reconciliation(
        changed, state, action, snapshot_fingerprint(changed)) is False
    with store.engine.begin() as conn:
        checkpoint = conn.execute(select(checkpoints)).mappings().one()
        position = conn.execute(select(positions)).mappings().one()
    assert checkpoint["stable_count"] == 1
    assert checkpoint["safe_resume"] is False
    assert position["shares"] == 2


def test_fingerprint_ignores_market_value_but_not_inventory():
    left = snapshot(positions_rows=({
        "conditionId": CONDITION, "asset": YES, "size": 2,
        "initialValue": 1, "currentValue": .9},))
    right = snapshot(positions_rows=({
        "conditionId": CONDITION, "asset": YES, "size": 2,
        "initialValue": 1, "currentValue": 1.1},))
    assert snapshot_fingerprint(left) == snapshot_fingerprint(right)
    changed = snapshot(positions_rows=({
        "conditionId": CONDITION, "asset": YES, "size": 3,
        "initialValue": 1, "currentValue": 1.1},))
    assert snapshot_fingerprint(left) != snapshot_fingerprint(changed)


def test_active_fill_streak_cooldown_survives_restart(store):
    state = UserRiskState()
    order = order_event()
    apply_user_event(state, order)
    store.record_event(order, state)
    for index in range(3):
        trade = trade_event(trade_id=f"trade-{index}")
        apply_user_event(state, trade)
        store.record_event(trade, state)

    restored = UserRiskState()
    store.hydrate_state(restored, (CONDITION,))
    assert restored.action == "KILL_FILL_STREAK_COOLDOWN"
    assert len(restored.streaks[CONDITION].timestamps) == 3


def test_signed_intents_are_known_before_post_and_can_be_acknowledged(store):
    store.register_signed_intents(CONDITION, ({
        "order_id": "0xintent", "token_id": YES, "outcome": "YES",
        "side": "BUY", "price": .53, "size": 20,
    },))
    assert store.known_order_ids((CONDITION,)) == {"0xintent"}
    store.mark_post_result("0xintent", "LIVE")
    with store.engine.begin() as conn:
        row = conn.execute(select(orders)).mappings().one()
    assert row["event_type"] == "POST_RESULT"
    assert row["status"] == "LIVE"


def test_signed_intent_batch_is_transactional(store):
    with pytest.raises(ValueError, match="unique"):
        store.register_signed_intents(CONDITION, (
            {"order_id": "same", "token_id": YES, "outcome": "YES",
             "price": .53, "size": 20},
            {"order_id": "same", "token_id": "2", "outcome": "NO",
             "price": .46, "size": 20},
        ))
    assert store.known_order_ids((CONDITION,)) == set()


def test_bulk_reconciled_status_requires_every_order_to_be_known(store):
    store.register_signed_intents(CONDITION, ({
        "order_id": "one", "token_id": YES, "outcome": "YES",
        "price": .53, "size": 20,
    },))
    store.mark_orders_status({"one"}, "CLOSED_RECONCILED")
    with store.engine.begin() as conn:
        row = conn.execute(select(orders)).mappings().one()
    assert row["status"] == "CLOSED_RECONCILED"
    with pytest.raises(RuntimeError, match="known order"):
        store.mark_orders_status({"one", "unknown"}, "CLOSED_RECONCILED")
