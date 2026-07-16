import json
import signal

import pytest

from phase2.quoter import (PaperState, QuoterConfig, build_plan, decide_action,
                           run_paper, size_cutoff_midpoint)


YES = "1" * 10
NO = "2" * 10
CONDITION = "0x" + "a" * 64


def config(**changes):
    values = dict(condition_id=CONDITION, yes_token_id=YES, no_token_id=NO,
                  size=20, max_capital_usd=20, expected_neg_risk=False,
                  interval_sec=0.01, cycles=1)
    values.update(changes)
    return QuoterConfig(**values)


def market(**changes):
    values = dict(active=True, closed=False, accepting_orders=True,
                  neg_risk=False, rewards={"min_size": 20, "max_spread": 4.5},
                  tokens=[{"token_id": YES, "outcome": "Yes"},
                          {"token_id": NO, "outcome": "No"}])
    values.update(changes)
    return values


def compact(**reward_changes):
    reward = {"mi": 20, "ma": 4.5, "e": True, "moas": 30}
    reward.update(reward_changes)
    return {"c": CONDITION, "r": reward}


def book(bid, ask, *, bid_size=100, ask_size=100, neg_risk=False, tick="0.01"):
    return {"bids": [{"price": str(bid), "size": str(bid_size)}],
            "asks": [{"price": str(ask), "size": str(ask_size)}],
            "neg_risk": neg_risk, "tick_size": tick}


def books():
    return {YES: book(.53, .54), NO: book(.46, .47)}


def test_size_cutoff_midpoint_ignores_dust():
    raw = {"bids": [{"price": ".53", "size": "1"},
                    {"price": ".52", "size": "20"}],
           "asks": [{"price": ".54", "size": "1"},
                    {"price": ".55", "size": "20"}],
           "tick_size": ".01"}
    top = size_cutoff_midpoint(raw, 20)
    assert top.bid == .53 and top.ask == .54
    assert top.adjusted_mid == pytest.approx(.535)


def test_builds_qualifying_two_sided_plan_under_cap():
    plan, tops = build_plan(config(), market(), compact(), books())
    assert [leg.price for leg in plan.legs] == [.53, .46]
    assert plan.total_notional == pytest.approx(19.8)
    assert plan.moas == 30
    assert set(tops) == {"YES", "NO"}


@pytest.mark.parametrize("bad_market", [
    market(active=False),
    market(closed=True),
    market(accepting_orders=False),
    market(neg_risk=True),
    market(rewards={"min_size": 21, "max_spread": 4.5}),
])
def test_market_risk_gates_fail_closed(bad_market):
    with pytest.raises(RuntimeError, match="fail-closed"):
        build_plan(config(), bad_market, compact(), books())


def test_cap_and_reward_zone_fail_closed():
    with pytest.raises(RuntimeError, match="capital"):
        build_plan(config(max_capital_usd=19), market(), compact(), books())
    wide = {YES: book(.44, .54), NO: book(.46, .47)}
    with pytest.raises(RuntimeError, match="reward zone"):
        build_plan(config(), market(), compact(), wide)


def test_token_and_reward_source_mismatches_fail_closed():
    wrong_tokens = market(tokens=[{"token_id": YES, "outcome": "No"},
                                  {"token_id": NO, "outcome": "Yes"}])
    with pytest.raises(RuntimeError, match="tokens"):
        build_plan(config(), wrong_tokens, compact(), books())
    with pytest.raises(RuntimeError, match="condition"):
        build_plan(config(), market(), {**compact(), "c": "0x" + "b" * 64}, books())
    with pytest.raises(RuntimeError, match="sources disagree"):
        build_plan(config(), market(), compact(mi=21), books())


def test_hold_avoids_churn_while_existing_quote_still_scores():
    plan, tops = build_plan(config(), market(), compact(), books())
    state = PaperState(plan=plan, placed_at=100)
    moved_books = {YES: book(.52, .54), NO: book(.46, .48)}
    desired, moved_tops = build_plan(config(), market(), compact(), moved_books)
    assert desired != plan
    assert decide_action(state, desired, moved_tops) == "HOLD"


def test_replace_when_existing_leg_leaves_reward_zone():
    plan, _ = build_plan(config(), market(), compact(), books())
    state = PaperState(plan=plan, placed_at=100)
    moved_books = {YES: book(.48, .49), NO: book(.51, .52)}
    desired, moved_tops = build_plan(config(), market(), compact(), moved_books)
    assert decide_action(state, desired, moved_tops) == "REPLACE"


class FakeAPI:
    def __init__(self):
        self.closed = False

    def snapshot(self, _config):
        return market(), compact(moas=0), books()

    def close(self):
        self.closed = True


def test_paper_run_never_loads_secrets_or_posts_orders(capsys):
    api = FakeAPI()
    previous = signal.getsignal(signal.SIGINT)
    assert run_paper(config(), api) == 0
    event = json.loads(capsys.readouterr().out)
    assert event["mode"] == "paper"
    assert event["action"] == "PLACE"
    assert event["would_score"] is True
    assert api.closed is True
    assert signal.getsignal(signal.SIGINT) is previous
