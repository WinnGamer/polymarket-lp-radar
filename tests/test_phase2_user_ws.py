import asyncio
import json

import pytest

from phase2.user_ws import (UserCredentials, UserEvent, UserRiskLimits,
                            UserRiskState, UserWSClient, apply_user_event,
                            apply_reconciliation, monitor_user,
                            parse_user_message, subscription_message)
from phase2.reconcile import ReconciliationSnapshot


CONDITION = "0x" + "a" * 64
YES = "1" * 10
NO = "2" * 10


def order_event(*, event_type="PLACEMENT", matched="0", order_id="order-1",
                token=YES, outcome="YES"):
    return UserEvent("order", CONDITION, {
        "event_type": "order", "id": order_id, "market": CONDITION,
        "asset_id": token, "side": "BUY", "original_size": "20",
        "size_matched": matched, "price": ".53", "outcome": outcome,
        "type": event_type, "status": "LIVE"})


def trade_event(status, *, trade_id="trade-1", amount="5", order_id="order-1",
                token=YES, outcome="YES"):
    return UserEvent("trade", CONDITION, {
        "event_type": "trade", "id": trade_id, "market": CONDITION,
        "asset_id": token, "status": status, "trader_side": "MAKER",
        "maker_orders": [{"order_id": order_id, "asset_id": token,
                          "matched_amount": amount, "price": ".53",
                          "outcome": outcome, "side": "BUY"}]})


def snapshot(*, orders=(), trades=(), positions=()):
    return ReconciliationSnapshot(
        (CONDITION,), tuple(orders), tuple(trades), tuple(positions), 123.0)


def test_subscription_contains_auth_but_no_extra_fields():
    creds = UserCredentials("key", "secret", "pass")
    payload = json.loads(subscription_message(creds, (CONDITION,)))
    assert payload == {"auth": {"apiKey": "key", "secret": "secret",
                                "passphrase": "pass"},
                       "markets": [CONDITION], "type": "user"}


def test_parser_scopes_order_and_trade_events():
    raw = json.dumps([order_event().payload,
                      {**trade_event("MATCHED").payload, "market": "0x" + "b" * 64}])
    events = parse_user_message(raw, {CONDITION})
    assert [event.kind for event in events] == ["order"]
    assert parse_user_message("not-json", {CONDITION}) == []


def test_partial_order_update_pulls_quotes_without_booking_inventory():
    state = UserRiskState()
    apply_user_event(state, order_event())
    assert apply_user_event(state, order_event(event_type="UPDATE", matched="5")) == (
        "PULL_ORDER_PARTIAL_FILL")
    assert state.orders["order-1"].size_matched == 5
    assert state.shares_by_token == {}


def test_inventory_changes_only_on_confirmed_and_is_idempotent():
    state = UserRiskState()
    apply_user_event(state, order_event())
    assert apply_user_event(state, trade_event("MATCHED"), now=100) == "PULL_FILL_PENDING"
    assert state.shares_by_token == {}
    assert apply_user_event(state, trade_event("MINED"), now=101) == "PULL_FILL_PENDING"
    assert apply_user_event(state, trade_event("CONFIRMED"), now=102) == (
        "PULL_CONFIRMED_FILL")
    assert state.shares_by_token[YES] == 5
    assert state.net_cost_usd == pytest.approx(2.65)
    apply_user_event(state, trade_event("CONFIRMED"), now=103)
    assert state.shares_by_token[YES] == 5
    assert state.confirmed_fills == 1


def test_failed_trade_never_changes_inventory():
    state = UserRiskState()
    apply_user_event(state, order_event())
    apply_user_event(state, trade_event("MATCHED"), now=100)
    assert apply_user_event(state, trade_event("FAILED"), now=101) == "TRADE_FAILED"
    assert not state.pending_fills and not state.shares_by_token


def test_inventory_limit_kills_after_confirmed_fill():
    state = UserRiskState()
    apply_user_event(state, order_event())
    limits = UserRiskLimits(max_abs_shares_per_token=4)
    apply_user_event(state, trade_event("MATCHED"), limits, now=100)
    assert apply_user_event(state, trade_event("CONFIRMED"), limits, now=101) == (
        "KILL_INVENTORY_LIMIT")
    assert apply_user_event(
        state, order_event(event_type="CANCELLATION"), limits, now=102) == (
            "KILL_INVENTORY_LIMIT")


def test_three_same_direction_fills_trigger_market_cooldown():
    state = UserRiskState()
    limits = UserRiskLimits(streak_limit=3, streak_window_sec=600, cooldown_sec=900)
    apply_user_event(state, order_event())
    for index in range(3):
        event = trade_event("CONFIRMED", trade_id=f"trade-{index}", amount="1")
        action = apply_user_event(state, event, limits, now=100 + index)
    assert action == "KILL_FILL_STREAK_COOLDOWN"
    assert state.streaks[CONDITION].cooldown_until == 100 + 2 + 900


def test_opposite_quote_side_resets_fill_streak():
    state = UserRiskState()
    limits = UserRiskLimits(streak_limit=3)
    apply_user_event(state, order_event())
    apply_user_event(state, order_event(order_id="order-2", token=NO, outcome="NO"))
    apply_user_event(state, trade_event("CONFIRMED", trade_id="trade-a", amount="1"),
                     limits, now=100)
    apply_user_event(state, trade_event("CONFIRMED", trade_id="trade-b", amount="1"),
                     limits, now=101)
    action = apply_user_event(
        state, trade_event("CONFIRMED", trade_id="trade-c", amount="1",
                           order_id="order-2", token=NO, outcome="NO"),
        limits, now=102)
    assert action == "PULL_CONFIRMED_FILL"
    assert len(state.streaks[CONDITION].timestamps) == 1


def test_unknown_maker_trade_fails_closed():
    state = UserRiskState()
    with pytest.raises(RuntimeError, match="cannot be attributed"):
        apply_user_event(state, trade_event("MATCHED"))


def test_clean_reconciliation_establishes_empty_baseline():
    state = UserRiskState(shares_by_token={YES: 5}, net_cost_usd=2.65)
    assert apply_reconciliation(state, snapshot()) == "HOLD"
    assert state.shares_by_token == {}
    assert state.net_cost_usd == 0
    assert state.reconciliations == 1
    assert state.last_reconciled_at == 123


def test_reconciliation_uses_positions_and_deduplicates_confirmed_ws_trade():
    state = UserRiskState()
    trade = trade_event("TRADE_STATUS_CONFIRMED").payload
    position = {"conditionId": CONDITION, "asset": YES, "size": 5,
                "initialValue": 2.65}
    assert apply_reconciliation(
        state, snapshot(trades=(trade,), positions=(position,))) == (
            "PULL_RECONCILED_POSITION")
    assert state.shares_by_token == {YES: 5}
    assert state.net_cost_usd == pytest.approx(2.65)
    apply_user_event(state, trade_event("CONFIRMED"), now=124)
    assert state.shares_by_token == {YES: 5}


def test_reconciliation_refuses_open_orders_and_pending_trades():
    order = {**order_event().payload, "market": CONDITION}
    state = UserRiskState()
    assert apply_reconciliation(state, snapshot(orders=(order,))) == (
        "KILL_RECONCILED_OPEN_ORDERS")
    assert apply_reconciliation(state, snapshot()) == "KILL_RECONCILED_OPEN_ORDERS"

    state = UserRiskState()
    assert apply_reconciliation(
        state, snapshot(trades=(trade_event("MATCHED").payload,))) == (
            "KILL_RECONCILED_PENDING_TRADES")


def test_reconciliation_rejects_out_of_scope_rows():
    position = {"conditionId": "0x" + "b" * 64, "asset": YES,
                "size": 1, "initialValue": .5}
    with pytest.raises(RuntimeError, match="escaped market scope"):
        apply_reconciliation(UserRiskState(), snapshot(positions=(position,)))


@pytest.mark.asyncio
async def test_monitor_reconciles_before_consuming_user_stream():
    class Reconciler:
        async def fetch(self):
            return snapshot()

    class Client:
        async def run(self, _credentials, _conditions, _handler, stop, reconcile):
            await reconcile()
            stop.set()

    state = await monitor_user(UserCredentials("key", "secret", "pass"),
                               (CONDITION,), 1, client=Client(),
                               reconciler=Reconciler())
    assert state.reconciliations == 1
    assert state.action == "HOLD"


@pytest.mark.asyncio
async def test_monitor_fails_closed_when_event_persistence_fails():
    class Store:
        def hydrate_state(self, _state, _conditions):
            return None

        def record_reconciliation(self, snapshot_value, _state, action, _digest):
            return action == "HOLD"

        def record_event(self, _event, _state):
            raise RuntimeError("database unavailable")

    class Reconciler:
        async def fetch(self):
            return snapshot()

    class Client:
        async def run(self, _credentials, _conditions, handler, stop, reconcile):
            await reconcile()
            await handler(order_event())
            stop.set()

    state = await monitor_user(
        UserCredentials("key", "secret", "pass"), (CONDITION,), 1,
        client=Client(), reconciler=Reconciler(), store=Store(),
        stable_snapshot_delay=0)
    assert state.action == "KILL_PERSISTENCE_FAILED"


@pytest.mark.asyncio
async def test_user_connection_sends_text_ping_and_receives_pong():
    stop = asyncio.Event()
    received = []

    class Socket:
        def __init__(self):
            self.sent = []
            self.messages = ["PONG", json.dumps(order_event().payload)]

        async def send(self, value):
            self.sent.append(value)

        async def recv(self):
            await asyncio.sleep(.01)
            return self.messages.pop(0)

        async def close(self, **_kwargs):
            stop.set()

    async def handler(event):
        received.append(event.kind)
        if event.kind == "order":
            stop.set()

    socket = Socket()
    client = UserWSClient(ping_interval=.01, pong_timeout=1)
    await client._consume(socket, {CONDITION}, handler, stop)
    assert "PING" in socket.sent
    assert received == ["pong", "order"]
