import pytest
from py_builder_relayer_client.signer import Signer

from phase2.ctf import build_merge_proposal
from phase2.inventory import analyze_inventory_values
from phase2.inventory_relayer import (AUTO_MERGE_CONFIRMATION,
                                      OnchainInventory, PairedMergeExecutor)
from phase2.relayer_payload import build_signed_batch
from phase2.store import Phase2Store


CONDITION = "0x" + "a" * 64
PRIVATE_KEY = "0x" + "1" * 64
WALLET = "0x" + "2" * 40
NOW = 1_000


class Relayer:
    def __init__(self, *, error=None):
        self.error = error
        self.posts = []

    def get_nonce(self, _address, _type):
        return {"nonce": "5"}

    def _post_request(self, method, path, body):
        self.posts.append((method, path, body))
        if self.error:
            raise self.error
        return {"transactionID": "tx-merge", "transactionHash": "0xabc"}

    def poll_until_state(self, **_kwargs):
        return {"state": "STATE_CONFIRMED", "transactionHash": "0xdef"}


class InventorySource:
    def __init__(self, snapshots):
        self.snapshots = list(snapshots)
        self.calls = 0

    def snapshot(self):
        self.calls += 1
        if len(self.snapshots) > 1:
            return self.snapshots.pop(0)
        return self.snapshots[0]


@pytest.fixture
def store(tmp_path):
    result = Phase2Store(f"sqlite+pysqlite:///{tmp_path / 'merge.db'}")
    result.create_schema()
    return result


def inventory(pusd, yes, no, allowance=2**256 - 1, operator=True):
    return OnchainInventory(pusd, yes, no, allowance, operator)


def executor(store, source, relayer=None):
    signer = Signer(PRIVATE_KEY, 137)
    return PairedMergeExecutor(
        store=store, signer=signer, relayer=relayer or Relayer(),
        inventory_source=source, owner=signer.address(), wallet=WALLET,
        neg_risk=True, confirmation=AUTO_MERGE_CONFIRMATION,
        max_merge_shares=5, clock=lambda: NOW)


def paired(shares=1):
    return analyze_inventory_values(CONDITION, shares, shares, shares)


def test_stable_exact_pair_is_merged_and_verified(store):
    source = InventorySource((
        inventory(25_000_000, 1_000_000, 1_000_000),
        inventory(26_000_000, 0, 0),
    ))
    relayer = Relayer()
    result = executor(store, source, relayer).execute(
        paired(), stable_snapshots=2)
    assert result.status == "CONFIRMED"
    assert result.amount_raw == 1_000_000
    assert result.nonce == "5"
    assert len(relayer.posts) == 1
    assert source.calls == 2


@pytest.mark.parametrize(("yes", "no", "state"), [
    (1, 0, "ONE_SIDED_YES"),
    (2, 1, "SKEWED_YES"),
])
def test_one_sided_and_skewed_inventory_never_submit(store, yes, no, state):
    source = InventorySource((inventory(25_000_000, yes, no),))
    relayer = Relayer()
    decision = analyze_inventory_values(CONDITION, yes, no, yes)
    assert decision.state == state
    assert executor(store, source, relayer).execute(
        decision, stable_snapshots=2) is None
    assert source.calls == 0
    assert relayer.posts == []


def test_unstable_or_onchain_mismatch_fails_before_post(store):
    source = InventorySource((inventory(25_000_000, 1_000_000, 0),))
    relayer = Relayer()
    with pytest.raises(RuntimeError, match="not stable"):
        executor(store, source, relayer).execute(
            paired(), stable_snapshots=1)
    with pytest.raises(RuntimeError, match="on-chain"):
        executor(store, source, relayer).execute(
            paired(), stable_snapshots=2)
    assert relayer.posts == []


def test_restart_cannot_retry_an_unresolved_merge(store):
    signer = Signer(PRIVATE_KEY, 137)
    decision = paired()
    proposal = build_merge_proposal(decision, neg_risk=True,
                                    max_shares=5)
    batch = build_signed_batch(
        proposal, signer, WALLET, 5, NOW + 600,
        expected_owner=signer.address(), now=NOW)
    store.record_ctf_proposal(proposal)
    store.record_signed_batch(batch)
    store.register_relayer_submission_intent(batch)

    source = InventorySource((
        inventory(25_000_000, 1_000_000, 1_000_000),))
    relayer = Relayer()
    with pytest.raises(RuntimeError, match="unresolved"):
        executor(store, source, relayer).execute(
            decision, stable_snapshots=2)
    assert source.calls == 0
    assert relayer.posts == []


def test_ambiguous_submit_is_not_retried_on_restart(store):
    source = InventorySource((
        inventory(25_000_000, 1_000_000, 1_000_000),))
    relayer = Relayer(error=OSError("connection dropped"))
    runner = executor(store, source, relayer)
    with pytest.raises(OSError, match="dropped"):
        runner.execute(paired(), stable_snapshots=2)
    with pytest.raises(RuntimeError, match="unresolved"):
        runner.execute(paired(), stable_snapshots=2)
    assert len(relayer.posts) == 1


def test_confirmation_and_cap_are_fail_closed(store):
    signer = Signer(PRIVATE_KEY, 137)
    source = InventorySource((inventory(0, 0, 0),))
    with pytest.raises(ValueError, match="confirmation"):
        PairedMergeExecutor(
            store=store, signer=signer, relayer=Relayer(),
            inventory_source=source, owner=signer.address(), wallet=WALLET,
            neg_risk=True, confirmation="", clock=lambda: NOW)
    with pytest.raises(ValueError, match="cap"):
        PairedMergeExecutor(
            store=store, signer=signer, relayer=Relayer(),
            inventory_source=source, owner=signer.address(), wallet=WALLET,
            neg_risk=True, confirmation=AUTO_MERGE_CONFIRMATION,
            max_merge_shares=21, clock=lambda: NOW)
