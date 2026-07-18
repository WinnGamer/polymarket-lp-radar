from types import SimpleNamespace

import pytest
from sqlalchemy import select, update

from phase2.inventory import (InventoryCoordinator, InventoryPolicy,
                              analyze_inventory_values,
                              analyze_reconciliation, analyze_risk_state)
from phase2.reconcile import ReconciliationSnapshot
from phase2.store import (SCHEMA_VERSION, Phase2Store, ctf_proposals,
                          inventory_decisions, schema_meta)


CONDITION = "0x" + "a" * 64
YES = "1"
NO = "2"


@pytest.fixture
def store(tmp_path):
    result = Phase2Store(f"sqlite+pysqlite:///{tmp_path / 'inventory.db'}")
    result.create_schema()
    return result


def test_flat_inventory_is_the_only_state_that_can_resume():
    decision = analyze_inventory_values(CONDITION, 0, 0, 0)
    assert decision.state == "FLAT"
    assert decision.action == "RESUME_ALLOWED"
    assert decision.can_resume is True
    assert decision.auto_execute is False


@pytest.mark.parametrize(("yes", "no", "state", "action", "paired", "excess"), [
    (5, 0, "ONE_SIDED_YES", "OWNER_REVIEW", 0, 5),
    (0, 4, "ONE_SIDED_NO", "OWNER_REVIEW", 0, 4),
    (5, 5, "PAIRED", "PROPOSE_MERGE", 5, 0),
    (7, 5, "SKEWED_YES", "PROPOSE_PARTIAL_MERGE_AND_REVIEW", 5, 2),
    (3, 8, "SKEWED_NO", "PROPOSE_PARTIAL_MERGE_AND_REVIEW", 3, 5),
])
def test_inventory_states_never_auto_execute(yes, no, state, action, paired, excess):
    decision = analyze_inventory_values(CONDITION, yes, no, 5)
    assert decision.state == state
    assert decision.action == action
    assert decision.paired_shares == paired
    assert decision.excess_shares == excess
    assert decision.can_resume is False
    assert decision.auto_execute is False


def test_hard_limit_and_negative_values_fail_closed():
    decision = analyze_inventory_values(CONDITION, 20.01, 0, 10)
    assert decision.state == "OVER_LIMIT"
    assert decision.action == "OWNER_INTERVENTION"
    with pytest.raises(RuntimeError, match="negative"):
        analyze_inventory_values(CONDITION, -1, 0, 0)
    with pytest.raises(RuntimeError, match="non-numeric"):
        analyze_inventory_values(CONDITION, float("nan"), 0, 0)


def test_resolved_inventory_waits_for_authoritative_redeemable_flag():
    waiting = analyze_inventory_values(CONDITION, 5, 0, 2,
                                       resolved=True, redeemable=False)
    ready = analyze_inventory_values(CONDITION, 5, 0, 2,
                                     resolved=True, redeemable=True)
    assert waiting.state == "RESOLVED_WAIT"
    assert waiting.action == "WAIT_REDEEMABLE"
    assert ready.state == "REDEEM_READY"
    assert ready.action == "PROPOSE_REDEEM"


def test_reconciliation_rejects_unknown_token_and_reads_redeemable():
    snapshot = ReconciliationSnapshot((CONDITION,), (), (), ({
        "conditionId": CONDITION, "asset": YES, "size": 5,
        "initialValue": 2, "redeemable": True,
    },), 1)
    assert analyze_reconciliation(
        snapshot, YES, NO, resolved=True).state == "REDEEM_READY"
    bad = ReconciliationSnapshot((CONDITION,), (), (), ({
        "conditionId": CONDITION, "asset": "unknown", "size": 1,
        "initialValue": 1,
    },), 1)
    with pytest.raises(RuntimeError, match="unknown token"):
        analyze_reconciliation(bad, YES, NO)


def test_risk_state_and_coordinator_persist_durable_proposal(store):
    state = SimpleNamespace(shares_by_token={YES: 7, NO: 5}, net_cost_usd=6)
    decision = analyze_risk_state(CONDITION, YES, NO, state)
    assert decision.state == "SKEWED_YES"
    recorded = InventoryCoordinator(store).record_state(CONDITION, YES, NO, state)
    assert recorded == decision
    with store.engine.begin() as conn:
        row = conn.execute(select(inventory_decisions)).mappings().one()
    assert row["state"] == "SKEWED_YES"
    assert row["action"] == "PROPOSE_PARTIAL_MERGE_AND_REVIEW"
    assert row["auto_execute"] is False
    assert row["details"]["can_resume"] is False


@pytest.mark.parametrize("old_version", [1, 2, 3, 4, 5])
def test_additive_schema_upgrade_from_older_versions(store, old_version):
    with store.engine.begin() as conn:
        conn.execute(update(schema_meta).where(
            schema_meta.c.id == 1).values(version=old_version))
    store.create_schema()
    with store.engine.begin() as conn:
        version = conn.execute(select(schema_meta.c.version)).scalar_one()
    assert version == SCHEMA_VERSION == 6


def test_unknown_token_in_risk_state_fails_closed():
    state = SimpleNamespace(shares_by_token={"unknown": 1}, net_cost_usd=1)
    with pytest.raises(RuntimeError, match="unknown token"):
        analyze_risk_state(CONDITION, YES, NO, state,
                           policy=InventoryPolicy())


def test_ctf_proposal_is_idempotently_persisted_and_never_executable(store):
    from phase2.ctf import build_merge_proposal

    proposal = build_merge_proposal(SimpleNamespace(
        condition_id=CONDITION, state="PAIRED", action="PROPOSE_MERGE",
        paired_shares=5), neg_risk=False)
    store.record_ctf_proposal(proposal)
    store.record_ctf_proposal(proposal)
    with store.engine.begin() as conn:
        rows = conn.execute(select(ctf_proposals)).mappings().all()
    assert len(rows) == 1
    assert rows[0]["status"] == "DRY_RUN"
    assert rows[0]["auto_execute"] is False
    executable = SimpleNamespace(**{**proposal.__dict__, "auto_execute": True})
    with pytest.raises(RuntimeError, match="executable"):
        store.record_ctf_proposal(executable)
