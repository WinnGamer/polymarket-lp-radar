import json
import asyncio

import pytest

from phase2.market_ws import (MarketEvent, PaperStreamState, apply_paper_event,
                              MarketWSClient, parse_market_message,
                              subscription_message)
from phase2.quoter import QuoteLeg, QuotePlan


CONDITION = "0x" + "a" * 64
YES = "1" * 10
NO = "2" * 10


def plan():
    return QuotePlan(CONDITION, (QuoteLeg("YES", YES, .53, 20),
                                 QuoteLeg("NO", NO, .46, 20)), 4.5, 20, 30)


def test_subscription_enables_custom_market_events():
    payload = json.loads(subscription_message((YES, NO)))
    assert payload == {"assets_ids": [YES, NO], "type": "market",
                       "custom_feature_enabled": True}


def test_parser_handles_snapshot_array_and_drops_foreign_assets():
    raw = json.dumps([
        {"event_type": "book", "market": CONDITION, "asset_id": YES,
         "bids": [], "asks": []},
        {"event_type": "book", "market": CONDITION, "asset_id": "999",
         "bids": [], "asks": []},
    ])
    events = parse_market_message(raw, CONDITION, {YES, NO})
    assert len(events) == 1 and events[0].token_id == YES


def test_parser_filters_price_changes_to_our_tokens():
    raw = json.dumps({"event_type": "price_change", "market": CONDITION,
                      "price_changes": [
                          {"asset_id": YES, "best_ask": ".54"},
                          {"asset_id": "999", "best_ask": ".01"}]})
    event = parse_market_message(raw, CONDITION, {YES, NO})[0]
    assert [change["asset_id"] for change in event.payload["price_changes"]] == [YES]


def test_tick_change_and_resolution_are_kill_events():
    state = PaperStreamState()
    tick = MarketEvent("tick_size_change", CONDITION, YES,
                       {"old_tick_size": ".01", "new_tick_size": ".001"})
    assert apply_paper_event(state, plan(), tick) == "KILL_REPRICE"
    assert state.tick_changes == 1
    resolved = MarketEvent("market_resolved", CONDITION,
                           payload={"winning_asset_id": YES})
    assert apply_paper_event(state, plan(), resolved) == "KILL_RESOLVED"
    assert state.resolved is True


def test_trade_at_our_bid_is_only_a_possible_fill():
    state = PaperStreamState()
    event = MarketEvent("last_trade_price", CONDITION, YES, {"price": ".53"})
    assert apply_paper_event(state, plan(), event) == "PULL_POSSIBLE_FILL"
    assert state.possible_fills == {YES}


def test_trade_above_bid_does_not_trigger_fill_model():
    state = PaperStreamState()
    event = MarketEvent("last_trade_price", CONDITION, YES, {"price": ".54"})
    assert apply_paper_event(state, plan(), event) == "HOLD"
    assert not state.possible_fills


def test_crossing_best_ask_pulls_paper_quotes():
    state = PaperStreamState()
    event = MarketEvent("best_bid_ask", CONDITION, NO, {"best_ask": ".46"})
    assert apply_paper_event(state, plan(), event) == "PULL_POSSIBLE_FILL"
    assert state.possible_fills == {NO}


def test_malformed_and_foreign_messages_are_ignored():
    assert parse_market_message("not-json", CONDITION, {YES, NO}) == []
    raw = json.dumps({"event_type": "market_resolved",
                      "market": "0x" + "b" * 64, "assets_ids": [YES, NO]})
    assert parse_market_message(raw, CONDITION, {YES, NO}) == []


@pytest.mark.asyncio
async def test_connection_consumer_sends_text_ping_and_receives_pong():
    stop = asyncio.Event()
    received = []

    class Socket:
        def __init__(self):
            self.sent = []
            self.messages = ["PONG", json.dumps({
                "event_type": "tick_size_change", "market": CONDITION,
                "asset_id": YES, "old_tick_size": ".01",
                "new_tick_size": ".001"})]

        async def send(self, value):
            self.sent.append(value)

        async def recv(self):
            await asyncio.sleep(.01)
            return self.messages.pop(0)

        async def close(self, **_kwargs):
            stop.set()

    async def handler(event):
        received.append(event.kind)
        if event.kind == "tick_size_change":
            stop.set()

    socket = Socket()
    client = MarketWSClient(ping_interval=.01, pong_timeout=1)
    await client._consume(socket, CONDITION, {YES, NO}, handler, stop)
    assert "PING" in socket.sent
    assert received == ["pong", "tick_size_change"]
