import asyncio

import pytest

from phase2.owner_quoter import (OwnerQuoteCycle, signed_order_hash,
                                 validate_post_results)
from phase2.quoter import QuoteLeg, QuotePlan
from phase2.recovery import RecoveryResult
from phase2.user_ws import UserCredentials


CONDITION = "0x" + "a" * 64
PLAN = QuotePlan(CONDITION, (
    QuoteLeg("YES", "1", .53, 20),
    QuoteLeg("NO", "2", .46, 20),
), 4.5, 20, 30)


def prepared():
    return (
        {"order_id": "yes-hash", "token_id": "1", "outcome": "YES",
         "side": "BUY", "price": .53, "size": 20, "signed": object()},
        {"order_id": "no-hash", "token_id": "2", "outcome": "NO",
         "side": "BUY", "price": .46, "size": 20, "signed": object()},
    )


def responses(second_success=True):
    return (
        {"success": True, "orderID": "yes-hash", "status": "live"},
        ({"success": True, "orderID": "no-hash", "status": "live"}
         if second_success else {"success": False, "errorMsg": "rejected"}),
    )


class Store:
    def __init__(self, sequence):
        self.sequence = sequence
        self.ids = set()

    def hydrate_state(self, _state, _conditions):
        self.sequence.append("hydrate")

    def register_signed_intents(self, _condition, intents):
        self.sequence.append("register")
        self.ids.update(item["order_id"] for item in intents)

    def mark_post_result(self, order_id, _status):
        assert order_id in self.ids
        self.sequence.append("mark")

    def mark_orders_status(self, order_ids, status):
        assert set(order_ids) <= self.ids
        self.sequence.append(f"status:{status}")


class Recovery:
    def __init__(self):
        self.calls = 0

    async def run(self, _state, _conditions):
        self.calls += 1
        return RecoveryResult("HOLD", True, 2, 0, 0)


class Gateway:
    def __init__(self, sequence, result=None):
        self.sequence = sequence
        self.result = result or responses()

    def prepare(self, _plan, _ticks):
        self.sequence.append("prepare")
        return prepared()

    def post(self, _prepared):
        self.sequence.append("post")
        return self.result

    def scoring(self, order_ids):
        self.sequence.append("scoring")
        return {order_id: True for order_id in order_ids}


class WS:
    async def run(self, *args):
        stop = next(item for item in args if isinstance(item, asyncio.Event))
        ready = args[-1]
        ready.set()
        await stop.wait()


class Heartbeat:
    def __init__(self, fail=False):
        self.fail = fail
        self.ids = []

    def post_heartbeat(self, heartbeat_id):
        self.ids.append(heartbeat_id)
        if self.fail:
            raise RuntimeError("offline")
        return {"heartbeat_id": f"heartbeat-{len(self.ids)}"}


class Canceller:
    def __init__(self):
        self.calls = []

    async def cancel(self, ids):
        self.calls.append(set(ids))
        return len(ids)


def cycle(*, gateway, store, heartbeat=None, canceller=None):
    return OwnerQuoteCycle(
        gateway=gateway, store=store, recovery=Recovery(),
        canceller=canceller or Canceller(),
        heartbeat_client=heartbeat or Heartbeat(), market_ws=WS(), user_ws=WS(),
        credentials=UserCredentials("key", "secret", "pass"),
        heartbeat_interval=.01, ready_timeout=.1,
    )


def test_post_results_require_exact_hash_and_two_live_legs():
    assert validate_post_results(prepared(), responses()) == {"yes-hash", "no-hash"}
    bad = (responses()[0], {"success": True, "orderID": "other", "status": "live"})
    with pytest.raises(RuntimeError, match="signed hash"):
        validate_post_results(prepared(), bad)


def test_v2_signed_order_hash_is_deterministic_and_bytes32():
    from py_clob_client_v2 import ClobClient, SignatureTypeV2
    from py_clob_client_v2.clob_types import (CreateOrderOptions, OrderArgsV2)
    from py_clob_client_v2.order_builder.constants import BUY

    client = ClobClient(
        host="https://clob.polymarket.com", chain_id=137,
        key="0x" + "1" * 64,
        signature_type=SignatureTypeV2.POLY_1271,
        funder="0x" + "2" * 40,
    )
    signed = client.builder.build_order(
        OrderArgsV2(token_id="1", price=.53, size=20, side=BUY),
        CreateOrderOptions(tick_size="0.01", neg_risk=False), version=2,
    )
    first = signed_order_hash(client, signed, False)
    second = signed_order_hash(client, signed, False)
    assert first == second
    assert first.startswith("0x") and len(first) == 66


@pytest.mark.asyncio
async def test_intents_are_persisted_before_batch_post_and_both_are_canceled():
    sequence = []
    store = Store(sequence)
    canceller = Canceller()
    heartbeat = Heartbeat()
    result = await cycle(gateway=Gateway(sequence), store=store,
                         canceller=canceller, heartbeat=heartbeat).run(
                             PLAN, {"YES": .01, "NO": .01}, .035)
    assert sequence.index("register") < sequence.index("post")
    assert result.posted == 2
    assert result.canceled_requested == 2
    assert result.safe_cleanup is True
    assert canceller.calls == [{"yes-hash", "no-hash"}]
    assert "status:CANCEL_REQUESTED" in sequence
    assert "status:CLOSED_RECONCILED" in sequence
    assert heartbeat.ids[0] == ""
    assert heartbeat.ids[1:] == [
        f"heartbeat-{index}" for index in range(1, len(heartbeat.ids))]


@pytest.mark.asyncio
async def test_partial_batch_post_cancels_the_single_accepted_leg():
    sequence = []
    store = Store(sequence)
    canceller = Canceller()
    result = await cycle(
        gateway=Gateway(sequence, responses(False)), store=store,
        canceller=canceller,
    ).run(PLAN, {"YES": .01, "NO": .01}, .01)
    assert result.action == "KILL_QUOTE_CYCLE_FAILED"
    assert result.posted == 1
    assert canceller.calls == [{"yes-hash"}]


@pytest.mark.asyncio
async def test_hash_mismatch_registers_and_cancels_returned_exchange_id():
    sequence = []
    bad = (responses()[0],
           {"success": True, "orderID": "returned-other", "status": "live"})
    canceller = Canceller()
    store = Store(sequence)
    result = await cycle(
        gateway=Gateway(sequence, bad), store=store, canceller=canceller,
    ).run(PLAN, {"YES": .01, "NO": .01}, .01)
    assert result.action == "KILL_QUOTE_CYCLE_FAILED"
    assert "returned-other" in store.ids
    assert canceller.calls == [{"yes-hash", "returned-other"}]


@pytest.mark.asyncio
async def test_scoring_is_checked_after_minimum_order_age():
    sequence = []
    scoring_plan = QuotePlan(PLAN.condition_id, PLAN.legs, 4.5, 20, 0)
    result = await cycle(
        gateway=Gateway(sequence), store=Store(sequence),
    ).run(scoring_plan, {"YES": .01, "NO": .01}, .01)
    assert result.action == "HOLD_SCORING"
    assert result.scoring == 2
    assert "scoring" in sequence


@pytest.mark.asyncio
async def test_heartbeat_failure_prevents_any_signing_or_posting():
    sequence = []
    result = await cycle(
        gateway=Gateway(sequence), store=Store(sequence),
        heartbeat=Heartbeat(fail=True),
    ).run(PLAN, {"YES": .01, "NO": .01}, .01)
    assert result.action in {"KILL_HEARTBEAT_FAILED", "KILL_SAFETY_CHANNEL_TIMEOUT"}
    assert "prepare" not in sequence
    assert "post" not in sequence
    assert result.posted == 0
