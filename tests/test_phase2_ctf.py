from types import SimpleNamespace

import pytest
from eth_abi import decode

import phase2.ctf as ctf


CONDITION = "0x" + "ab" * 32


def decision(**changes):
    values = {
        "condition_id": CONDITION, "state": "PAIRED",
        "action": "PROPOSE_MERGE", "paired_shares": 5.25,
    }
    values.update(changes)
    return SimpleNamespace(**values)


def test_merge_calldata_round_trips_exact_ctf_arguments():
    proposal = ctf.build_merge_proposal(decision())
    call = proposal.calls[0]
    assert proposal.kind == "MERGE"
    assert proposal.amount_raw == 5_250_000
    assert proposal.auto_execute is False
    assert call.target == ctf.CTF
    assert call.value == "0"
    assert call.data[:10] == "0x9e7212ad"
    args = decode(
        ["address", "bytes32", "bytes32", "uint256[]", "uint256"],
        bytes.fromhex(call.data[10:]),
    )
    assert args[0].lower() == ctf.PUSD.lower()
    assert args[1] == bytes(32)
    assert args[2] == bytes.fromhex(CONDITION[2:])
    assert args[3] == (1, 2)
    assert args[4] == 5_250_000


def test_merge_accepts_partial_pair_but_rejects_wrong_state_and_amounts():
    skewed = decision(state="SKEWED_YES",
                      action="PROPOSE_PARTIAL_MERGE_AND_REVIEW",
                      paired_shares=3)
    assert ctf.build_merge_proposal(skewed).amount_raw == 3_000_000
    with pytest.raises(RuntimeError, match="not merge-proposable"):
        ctf.build_merge_proposal(decision(action="OWNER_REVIEW"))
    with pytest.raises(ValueError, match="cap"):
        ctf.build_merge_proposal(decision(paired_shares=20.01))
    with pytest.raises(ValueError, match="precision"):
        ctf.shares_to_raw("1.0000001")


def test_redeem_requires_authoritative_ready_state_and_has_no_amount():
    ready = decision(state="REDEEM_READY", action="PROPOSE_REDEEM")
    proposal = ctf.build_redeem_proposal(ready)
    call = proposal.calls[0]
    assert proposal.kind == "REDEEM"
    assert proposal.amount_raw is None
    assert call.data[:10] == "0x01b7037c"
    args = decode(["address", "bytes32", "bytes32", "uint256[]"],
                  bytes.fromhex(call.data[10:]))
    assert args[2] == bytes.fromhex(CONDITION[2:])
    assert args[3] == (1, 2)
    with pytest.raises(RuntimeError, match="not authoritative"):
        ctf.build_redeem_proposal(
            decision(state="RESOLVED_WAIT", action="WAIT_REDEEMABLE"))


def test_approval_proposal_contains_erc20_and_erc1155_calls_for_each_spender():
    proposal = ctf.build_approval_proposal(CONDITION)
    assert proposal.kind == "APPROVALS"
    assert len(proposal.calls) == 6
    for index, spender in enumerate(ctf.REQUIRED_SPENDERS):
        erc20, erc1155 = proposal.calls[index * 2:index * 2 + 2]
        assert erc20.target == ctf.PUSD
        assert erc20.data[:10] == "0x095ea7b3"
        approved, amount = decode(["address", "uint256"],
                                  bytes.fromhex(erc20.data[10:]))
        assert approved.lower() == spender.lower()
        assert amount == ctf.MAX_UINT256
        assert erc1155.target == ctf.CTF
        assert erc1155.data[:10] == "0xa22cb465"
        operator, enabled = decode(["address", "bool"],
                                   bytes.fromhex(erc1155.data[10:]))
        assert operator.lower() == spender.lower()
        assert enabled is True


def test_single_collateral_approval_is_allowlisted_and_idempotent():
    proposal = ctf.build_collateral_approval_proposal(CONDITION)
    assert proposal.kind == "APPROVE_PUSD"
    assert proposal.auto_execute is False
    assert len(proposal.calls) == 1
    call = proposal.calls[0]
    assert call.target == ctf.PUSD
    approved, amount = decode(["address", "uint256"],
                              bytes.fromhex(call.data[10:]))
    assert approved.lower() == ctf.NEG_RISK_EXCHANGE.lower()
    assert amount == ctf.MAX_UINT256
    with pytest.raises(RuntimeError, match="allowlisted"):
        ctf.build_collateral_approval_proposal(
            CONDITION, spender="0x" + "1" * 40)


def test_allowance_check_is_case_insensitive_and_fail_closed():
    response = {"allowances": {
        spender.lower(): str(ctf.MAX_UINT256)
        for spender in ctf.REQUIRED_SPENDERS
    }}
    result = ctf.check_allowances(response, required_raw=20_000_000)
    assert result.sufficient is True
    short = {"allowances": dict(response["allowances"])}
    short["allowances"][ctf.CTF_EXCHANGE.lower()] = "1"
    result = ctf.check_allowances(short, required_raw=20_000_000)
    assert result.sufficient is False
    assert len(result.missing) == 1
    malformed = {"allowances": dict(response["allowances"])}
    malformed["allowances"][ctf.NEG_RISK_ADAPTER.lower()] = "bad"
    result = ctf.check_allowances(malformed, required_raw=1)
    assert result.sufficient is False
    assert len(result.malformed) == 1
    with pytest.raises(RuntimeError, match="malformed allowance"):
        ctf.check_allowances([], required_raw=1)


def test_proposal_is_deterministic_public_and_has_no_submission_surface():
    first = ctf.build_merge_proposal(decision())
    second = ctf.build_merge_proposal(decision())
    assert first.digest == second.digest
    assert first.public_dict()["auto_execute"] is False
    assert not hasattr(ctf, "RelayClient")
    assert not hasattr(ctf, "execute_deposit_wallet_batch")


def test_coordinator_persists_only_merge_or_redeem_proposals():
    class Store:
        def __init__(self):
            self.proposals = []

        def record_ctf_proposal(self, proposal):
            self.proposals.append(proposal)

    store = Store()
    coordinator = ctf.CtfProposalCoordinator(store)
    merge = coordinator.record_for_decision(decision())
    assert merge.kind == "MERGE"
    flat = coordinator.record_for_decision(
        decision(state="FLAT", action="RESUME_ALLOWED", paired_shares=0))
    assert flat is None
    redeem = coordinator.record_for_decision(
        decision(state="REDEEM_READY", action="PROPOSE_REDEEM"))
    assert redeem.kind == "REDEEM"
    assert [proposal.kind for proposal in store.proposals] == ["MERGE", "REDEEM"]
