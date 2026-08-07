import asyncio
from types import SimpleNamespace

import pytest

from phase2.owner_quoter import (CycleResult, LiveOrderGateway, OwnerInventoryGate, OwnerQuoteCycle,
                                 OwnerQuoteSession, PublicPlanSource,
                                 _safe_exception_label,
                                 assert_no_preexisting_open_orders,
                                 signed_order_hash,
                                 validate_post_results)
from phase2.quoter import BookTop, QuoteLeg, QuotePlan
from phase2.recovery import RecoveryResult
from phase2.user_ws import UserCredentials, UserRiskState
from phase2.user_ws import UserEvent
from phase2.user_ws import FillRecord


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


def test_confirmed_fill_requires_a_matching_post_farm_position_increase():
    """A maker ID inside an aggregate trade alone must not trigger an exit."""
    order_id = "bot-buy"
    state = UserRiskState()
    state.orders[order_id] = SimpleNamespace(
        token_id="1", outcome="YES", side="BUY", price=.53)
    trade = {
        "id": "aggregate-trade", "market": CONDITION, "status": "CONFIRMED",
        "maker_orders": [{"order_id": order_id, "asset_id": "1",
                          "outcome": "YES", "side": "BUY",
                          "matched_amount": "20", "price": ".53"}],
    }
    no_delta = SimpleNamespace(trades=(trade,), positions=())
    increased = SimpleNamespace(
        trades=(trade,), positions=({"asset": "1", "size": 20},))

    assert OwnerQuoteCycle._confirmed_owned_buy_fills(
        no_delta, state, {order_id}, baseline_positions={}) == ()
    fills = OwnerQuoteCycle._confirmed_owned_buy_fills(
        increased, state, {order_id}, baseline_positions={})
    assert [(fill.order_id, fill.size, fill.price) for fill in fills] == [
        (order_id, 20, .53)]


def test_http_failure_diagnostic_keeps_only_the_status_code():
    import httpx

    request = httpx.Request("POST", "https://example.invalid/private")
    response = httpx.Response(429, request=request, text="sensitive body")
    error = httpx.HTTPStatusError("too many requests", request=request,
                                  response=response)
    assert _safe_exception_label(error) == "HTTP_429"


class OpenOrdersClient:
    def __init__(self, response):
        self.response = response

    def get_open_orders(self):
        return self.response


def test_live_autofarm_requires_an_empty_account_orderbook():
    assert_no_preexisting_open_orders(OpenOrdersClient([]))
    with pytest.raises(RuntimeError, match="zero pre-existing open orders"):
        assert_no_preexisting_open_orders(OpenOrdersClient([{"id": "manual"}]))


@pytest.mark.parametrize("response", [None, {}, ["bad-order"]])
def test_live_autofarm_rejects_malformed_open_order_snapshots(response):
    with pytest.raises(RuntimeError, match="malformed"):
        assert_no_preexisting_open_orders(OpenOrdersClient(response))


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

    def record_event(self, _event, _state):
        self.sequence.append("event")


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
        heartbeat_interval=.01, ready_timeout=.1, scoring_buffer=0,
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


def test_break_even_exit_is_a_post_only_sell_at_the_confirmed_buy_price(monkeypatch):
    captured = []

    class Client:
        def create_order(self, args, options):
            captured.append((args, options))
            return object()

    monkeypatch.setattr("phase2.owner_quoter.signed_order_hash",
                        lambda *_args: "exit-hash")
    fill = FillRecord("trade", "buy-hash", CONDITION, "2", "NO", "BUY", 20, .65)
    prepared = LiveOrderGateway(Client(), neg_risk=True).prepare_break_even_exit(
        (fill,), {"NO": .01})
    assert prepared == ({"order_id": "exit-hash", "token_id": "2", "outcome": "NO",
                         "side": "SELL", "price": .65, "size": 20,
                         "signed": prepared[0]["signed"]},)
    assert captured[0][0].price == .65
    assert captured[0][0].size == 20
    assert captured[0][0].side == "SELL"
    assert captured[0][1].neg_risk is True


def test_public_reprice_guard_uses_full_book_tops_not_tick_map():
    source = object.__new__(PublicPlanSource)
    source._snapshot = lambda: (PLAN, {
        "YES": BookTop(.53, .54, .535, .01),
        "NO": BookTop(.46, .47, .465, .01),
    })
    assert source.quote_still_valid(PLAN) is True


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
    assert result.action.startswith("KILL_QUOTE_CYCLE_FAILED:VALIDATE_POST:")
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
    assert result.action.startswith("KILL_QUOTE_CYCLE_FAILED:VALIDATE_POST:")
    assert "returned-other" in store.ids
    assert canceller.calls == [{"yes-hash", "returned-other"}]


@pytest.mark.asyncio
async def test_scoring_is_checked_after_minimum_order_age():
    sequence = []
    scoring_plan = QuotePlan(PLAN.condition_id, PLAN.legs, 4.5, 20, .001)
    result = await cycle(
        gateway=Gateway(sequence), store=Store(sequence),
    ).run(scoring_plan, {"YES": .01, "NO": .01}, .02)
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


@pytest.mark.asyncio
async def test_live_reprice_guard_pulls_and_cleans_current_quote():
    class Guard:
        def quote_still_valid(self, _plan):
            return False

    sequence = []
    store = Store(sequence)
    canceller = Canceller()
    runner = OwnerQuoteCycle(
        gateway=Gateway(sequence), store=store, recovery=Recovery(),
        canceller=canceller, heartbeat_client=Heartbeat(), market_ws=WS(),
        user_ws=WS(), credentials=UserCredentials("key", "secret", "pass"),
        heartbeat_interval=.01, ready_timeout=.1, quote_guard=Guard(),
        reprice_interval=.001, scoring_buffer=0,
    )
    result = await runner.run(PLAN, {"YES": .01, "NO": .01}, .1)
    assert result.action == "PULL_REPRICE"
    assert result.safe_cleanup is True
    assert canceller.calls == [{"yes-hash", "no-hash"}]


@pytest.mark.asyncio
async def test_exchange_cancellation_event_pulls_remaining_leg_without_requote():
    sequence = []
    store = Store(sequence)

    class CancelUserWS:
        async def run(self, _credentials, _conditions, handler, stop,
                      _reconcile, ready):
            ready.set()
            while not store.ids and not stop.is_set():
                await asyncio.sleep(.001)
            if stop.is_set():
                return
            await handler(UserEvent("order", CONDITION, {
                "id": "yes-hash", "market": CONDITION, "asset_id": "1",
                "side": "BUY", "original_size": "20", "size_matched": "0",
                "price": ".53", "outcome": "YES", "type": "CANCELLATION",
                "status": "CANCELED",
            }))
            await stop.wait()

    canceller = Canceller()
    runner = OwnerQuoteCycle(
        gateway=Gateway(sequence), store=store, recovery=Recovery(),
        canceller=canceller, heartbeat_client=Heartbeat(), market_ws=WS(),
        user_ws=CancelUserWS(),
        credentials=UserCredentials("key", "secret", "pass"),
        heartbeat_interval=.01, ready_timeout=.1, scoring_buffer=0,
    )
    result = await runner.run(PLAN, {"YES": .01, "NO": .01}, .1)
    assert result.action == "PULL_ORDER_CANCELLED"
    assert result.safe_cleanup is True
    assert canceller.calls == [{"yes-hash", "no-hash"}]


@pytest.mark.asyncio
async def test_session_requotes_only_after_clean_reprice():
    class Source:
        def __init__(self):
            self.calls = 0

        def snapshot(self):
            self.calls += 1
            return PLAN, {"YES": .01, "NO": .01}

    class Cycles:
        def __init__(self):
            self.results = [
                CycleResult("PULL_REPRICE", 2, 2, True, 2),
                CycleResult("HOLD_SCORING", 2, 2, True, 2),
            ]

        async def run(self, _plan, _ticks, _remaining, **_kwargs):
            return self.results.pop(0)

    source = Source()
    result = await OwnerQuoteSession(
        Cycles(), source, reprice_cooldown=0,
    ).run(session_sec=1, max_cycles=3)
    assert result.action == "HOLD_SCORING"
    assert result.cycles == 2
    assert result.posted == 4
    assert result.canceled_requested == 4
    assert result.scoring_checks_passed == 2
    assert source.calls == 2


@pytest.mark.asyncio
async def test_session_never_requotes_after_fill_signal():
    class Source:
        calls = 0

        def snapshot(self):
            self.calls += 1
            return PLAN, {"YES": .01, "NO": .01}

    class FilledCycle:
        async def run(self, _plan, _ticks, _remaining, **_kwargs):
            return CycleResult("PULL_CONFIRMED_FILL", 2, 2, False, 0)

    source = Source()
    result = await OwnerQuoteSession(
        FilledCycle(), source, reprice_cooldown=0,
    ).run(session_sec=1, max_cycles=3)
    assert result.action == "PULL_CONFIRMED_FILL"
    assert result.cycles == 1
    assert source.calls == 1


@pytest.mark.asyncio
async def test_session_stops_at_hard_reprice_cycle_limit():
    class Source:
        def snapshot(self):
            return PLAN, {"YES": .01, "NO": .01}

    class AlwaysReprice:
        async def run(self, _plan, _ticks, _remaining, **_kwargs):
            return CycleResult("PULL_REPRICE", 2, 2, True, 0)

    result = await OwnerQuoteSession(
        AlwaysReprice(), Source(), reprice_cooldown=0,
    ).run(session_sec=1, max_cycles=2)
    assert result.action == "KILL_SESSION_REPRICE_LIMIT"
    assert result.cycles == 2
    assert result.safe_cleanup is True


@pytest.mark.asyncio
async def test_operator_stop_cancels_and_reconciles_live_pair():
    sequence = []
    external = asyncio.Event()
    runner = cycle(gateway=Gateway(sequence), store=Store(sequence))
    task = asyncio.create_task(runner.run(
        PLAN, {"YES": .01, "NO": .01}, 1, external_stop=external))
    while "post" not in sequence:
        await asyncio.sleep(.001)
    external.set()
    result = await task
    assert result.action == "PULL_OPERATOR_STOP"
    assert result.canceled_requested == 2
    assert result.safe_cleanup is True


@pytest.mark.asyncio
async def test_operator_stop_before_ready_never_signs_or_posts():
    sequence = []
    external = asyncio.Event()
    external.set()
    result = await cycle(
        gateway=Gateway(sequence), store=Store(sequence),
    ).run(PLAN, {"YES": .01, "NO": .01}, .1, external_stop=external)
    assert result.action == "PULL_OPERATOR_STOP"
    assert result.safe_cleanup is True
    assert "prepare" not in sequence
    assert "post" not in sequence


@pytest.mark.asyncio
async def test_existing_inventory_is_classified_before_any_new_post():
    class InventoryRecovery:
        async def run(self, state, _conditions):
            state.shares_by_token = {"1": 5}
            state.net_cost_usd = 2.5
            return RecoveryResult("PULL_RECONCILED_POSITION", False, 1, 0, 0)

    class Coordinator:
        def record_state(self, _condition, _yes, _no, state, **_kwargs):
            assert state.shares_by_token == {"1": 5}
            return type("Decision", (), {"state": "ONE_SIDED_YES"})()

    class CtfCoordinator:
        called = False

        def record_for_decision(self, decision):
            assert decision.state == "ONE_SIDED_YES"
            self.called = True

    ctf = CtfCoordinator()

    sequence = []
    runner = OwnerQuoteCycle(
        gateway=Gateway(sequence), store=Store(sequence),
        recovery=InventoryRecovery(), canceller=Canceller(),
        heartbeat_client=Heartbeat(), market_ws=WS(), user_ws=WS(),
        credentials=UserCredentials("key", "secret", "pass"),
        inventory_coordinator=Coordinator(),
        ctf_coordinator=ctf,
    )
    result = await runner.run(PLAN, {"YES": .01, "NO": .01}, .1)
    assert result.action == "PULL_RECONCILED_POSITION"
    assert result.inventory_state == "ONE_SIDED_YES"
    assert result.posted == 0
    assert "post" not in sequence
    assert ctf.called is True


@pytest.mark.asyncio
async def test_stable_paired_inventory_merges_before_any_new_post():
    class PairedRecovery:
        async def run(self, state, _conditions):
            state.shares_by_token = {"1": 1, "2": 1}
            state.net_cost_usd = 1
            return RecoveryResult(
                "PULL_RECONCILED_POSITION", False, 2, 0, 0)

    class Coordinator:
        def record_state(self, *_args, **_kwargs):
            return SimpleNamespace(state="PAIRED")

    class CtfCoordinator:
        def record_for_decision(self, decision):
            assert decision.state == "PAIRED"

    class MergeExecutor:
        def execute(self, decision, *, stable_snapshots):
            assert decision.state == "PAIRED"
            assert stable_snapshots == 2
            return SimpleNamespace(status="CONFIRMED")

    sequence = []
    runner = OwnerQuoteCycle(
        gateway=Gateway(sequence), store=Store(sequence),
        recovery=PairedRecovery(), canceller=Canceller(),
        heartbeat_client=Heartbeat(), market_ws=WS(), user_ws=WS(),
        credentials=UserCredentials("key", "secret", "pass"),
        inventory_coordinator=Coordinator(),
        ctf_coordinator=CtfCoordinator(), merge_executor=MergeExecutor(),
    )
    result = await runner.run(PLAN, {"YES": .01, "NO": .01}, .1)
    assert result.action == "PULL_MERGE_CONFIRMED_RECONCILE"
    assert result.inventory_state == "FLAT_PENDING_RECONCILIATION"
    assert result.safe_cleanup is False
    assert result.posted == 0
    assert "post" not in sequence


@pytest.mark.asyncio
async def test_paired_merge_failure_stays_fail_closed():
    class PairedRecovery:
        async def run(self, state, _conditions):
            state.shares_by_token = {"1": 1, "2": 1}
            return RecoveryResult(
                "PULL_RECONCILED_POSITION", False, 2, 0, 0)

    class Coordinator:
        def record_state(self, *_args, **_kwargs):
            return SimpleNamespace(state="PAIRED")

    class MergeExecutor:
        def execute(self, _decision, **_kwargs):
            raise RuntimeError("relayer unavailable")

    sequence = []
    runner = OwnerQuoteCycle(
        gateway=Gateway(sequence), store=Store(sequence),
        recovery=PairedRecovery(), canceller=Canceller(),
        heartbeat_client=Heartbeat(), market_ws=WS(), user_ws=WS(),
        credentials=UserCredentials("key", "secret", "pass"),
        inventory_coordinator=Coordinator(), merge_executor=MergeExecutor(),
    )
    result = await runner.run(PLAN, {"YES": .01, "NO": .01}, .1)
    assert result.action == "KILL_INVENTORY_MERGE_FAILED"
    assert result.safe_cleanup is False
    assert "post" not in sequence


@pytest.mark.asyncio
async def test_inventory_gate_merges_stable_pair_without_order_gateway():
    class Store:
        def hydrate_state(self, state, _conditions):
            state.shares_by_token = {}

    class Recovery:
        async def run(self, state, _conditions):
            state.shares_by_token = {"1": 1, "2": 1}
            state.net_cost_usd = 1
            return RecoveryResult(
                "PULL_RECONCILED_POSITION", False, 2, 0, 0)

    class Coordinator:
        def record_state(self, *_args):
            return SimpleNamespace(state="PAIRED", action="PROPOSE_MERGE")

    class Ctf:
        def record_for_decision(self, decision):
            assert decision.state == "PAIRED"

    class Merge:
        def execute(self, decision, *, stable_snapshots):
            assert decision.state == "PAIRED"
            assert stable_snapshots == 2
            return SimpleNamespace(status="CONFIRMED")

    result = await OwnerInventoryGate(
        store=Store(), recovery=Recovery(),
        inventory_coordinator=Coordinator(), ctf_coordinator=Ctf(),
        merge_executor=Merge(),
    ).run(PLAN)
    assert result.action == "PULL_MERGE_CONFIRMED_RECONCILE"
    assert result.inventory_state == "FLAT_PENDING_RECONCILIATION"
    assert result.merged is True
    assert result.safe_cleanup is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("state", "action"),
    (("ONE_SIDED_YES", "OWNER_REVIEW"),
     ("SKEWED_NO", "PROPOSE_PARTIAL_MERGE_AND_REVIEW")),
)
async def test_inventory_gate_never_merges_unbalanced_inventory(state, action):
    class Store:
        def hydrate_state(self, risk, _conditions):
            risk.shares_by_token = {}

    class Recovery:
        async def run(self, risk, _conditions):
            risk.shares_by_token = {"1": 1}
            return RecoveryResult(
                "PULL_RECONCILED_POSITION", False, 2, 0, 0)

    class Coordinator:
        def record_state(self, *_args):
            return SimpleNamespace(state=state, action=action)

    class Ctf:
        def record_for_decision(self, _decision):
            pass

    class Merge:
        called = False

        def execute(self, _decision, **_kwargs):
            self.called = True
            return None

    merge = Merge()
    result = await OwnerInventoryGate(
        store=Store(), recovery=Recovery(),
        inventory_coordinator=Coordinator(), ctf_coordinator=Ctf(),
        merge_executor=merge,
    ).run(PLAN)
    assert result.action == f"PULL_{action}"
    assert result.inventory_state == state
    assert result.merged is False
    assert merge.called is True


@pytest.mark.asyncio
async def test_inventory_gate_flat_is_read_only_success():
    class Store:
        def hydrate_state(self, state, _conditions):
            state.shares_by_token = {}

    class Recovery:
        async def run(self, _state, _conditions):
            return RecoveryResult("HOLD", True, 2, 0, 0)

    result = await OwnerInventoryGate(
        store=Store(), recovery=Recovery(),
        inventory_coordinator=None, ctf_coordinator=None,
        merge_executor=None,
    ).run(PLAN)
    assert result.action == "HOLD_INVENTORY_FLAT"
    assert result.safe_cleanup is True
    assert result.inventory_state == "FLAT"
