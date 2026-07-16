import asyncio
import json

import pytest

from phase2.user_ws import (UserCredentials, UserEvent, UserRiskLimits,
                            UserRiskState, UserWSClient, apply_user_event,
                            parse_user_message, subscription_message)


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
