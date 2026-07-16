"""Deterministic CTF calldata proposals; this module cannot submit transactions."""
from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from decimal import Decimal, InvalidOperation
from typing import Any

from eth_abi import encode
from eth_utils import is_address, keccak, to_checksum_address
from py_builder_relayer_client.models import DepositWalletCall


PUSD = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
CTF = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
CTF_EXCHANGE = "0xE111180000d2663C0091e4f400237545B87B996B"
NEG_RISK_EXCHANGE = "0xe2222d279d744050d28e00520010520000310F59"
LEGACY_NEG_RISK_ADAPTER = "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296"
CTF_COLLATERAL_ADAPTER = "0xAdA100Db00Ca00073811820692005400218FcE1f"
NEG_RISK_CTF_COLLATERAL_ADAPTER = "0xadA2005600Dec949baf300f4C6120000bDB6eAab"
ZERO_BYTES32 = bytes(32)
INDEX_SETS = [1, 2]
PUSD_DECIMALS = 6
MAX_UINT256 = 2**256 - 1
REQUIRED_SPENDERS = (
    CTF_EXCHANGE, NEG_RISK_EXCHANGE,
    CTF_COLLATERAL_ADAPTER, NEG_RISK_CTF_COLLATERAL_ADAPTER,
)


@dataclass(frozen=True)
class CtfProposal:
    kind: str
    condition_id: str
    amount_shares: float | None
    amount_raw: int | None
    calls: tuple[DepositWalletCall, ...]
    digest: str
    auto_execute: bool = False

    def public_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind, "condition_id": self.condition_id,
            "amount_shares": self.amount_shares, "amount_raw": self.amount_raw,
            "calls": [asdict(call) for call in self.calls],
            "digest": self.digest, "auto_execute": self.auto_execute,
        }


@dataclass(frozen=True)
class ApprovalCheck:
    sufficient: bool
    missing: tuple[str, ...]
    malformed: tuple[str, ...]
    required_raw: int


class CtfProposalCoordinator:
    """Persist dry-run proposals derived from authoritative inventory decisions."""

    def __init__(self, store: Any, *, neg_risk: bool,
                 max_merge_shares: float = 20.0):
        if max_merge_shares <= 0:
            raise ValueError("max_merge_shares must be positive")
        if not isinstance(neg_risk, bool):
            raise TypeError("neg_risk routing must be explicit")
        self.store = store
        self.neg_risk = neg_risk
        self.max_merge_shares = max_merge_shares

    def record_for_decision(self, decision: Any) -> CtfProposal | None:
        proposal: CtfProposal | None = None
        if decision.action in {"PROPOSE_MERGE",
                               "PROPOSE_PARTIAL_MERGE_AND_REVIEW"}:
            proposal = build_merge_proposal(
                decision, neg_risk=self.neg_risk,
                max_shares=self.max_merge_shares)
        elif decision.state == "REDEEM_READY" and decision.action == "PROPOSE_REDEEM":
            proposal = build_redeem_proposal(
                decision, neg_risk=self.neg_risk)
        if proposal is not None:
            self.store.record_ctf_proposal(proposal)
        return proposal


def build_split_proposal(condition_id: str, amount_shares: Any, *,
                         neg_risk: bool,
                         max_shares: float = 5.0) -> CtfProposal:
    amount_raw = shares_to_raw(amount_shares, max_shares=max_shares)
    condition = _condition_bytes(condition_id)
    data = _calldata(
        "splitPosition(address,bytes32,bytes32,uint256[],uint256)",
        ["address", "bytes32", "bytes32", "uint256[]", "uint256"],
        [to_checksum_address(PUSD), ZERO_BYTES32, condition,
         INDEX_SETS, amount_raw],
    )
    call = DepositWalletCall(_ctf_adapter(neg_risk), "0", data)
    return _proposal("SPLIT", condition_id, float(amount_shares),
                     amount_raw, (call,))


def build_merge_proposal(decision: Any, *, neg_risk: bool,
                         max_shares: float = 20.0) -> CtfProposal:
    if decision.action not in {"PROPOSE_MERGE",
                               "PROPOSE_PARTIAL_MERGE_AND_REVIEW"}:
        raise RuntimeError("fail-closed: inventory is not merge-proposable")
    amount_raw = shares_to_raw(decision.paired_shares, max_shares=max_shares)
    condition = _condition_bytes(decision.condition_id)
    data = _calldata(
        "mergePositions(address,bytes32,bytes32,uint256[],uint256)",
        ["address", "bytes32", "bytes32", "uint256[]", "uint256"],
        [to_checksum_address(PUSD), ZERO_BYTES32, condition,
         INDEX_SETS, amount_raw],
    )
    call = DepositWalletCall(_ctf_adapter(neg_risk), "0", data)
    return _proposal("MERGE", decision.condition_id, decision.paired_shares,
                     amount_raw, (call,))


def build_redeem_proposal(decision: Any, *, neg_risk: bool) -> CtfProposal:
    if decision.state != "REDEEM_READY" or decision.action != "PROPOSE_REDEEM":
        raise RuntimeError("fail-closed: redemption is not authoritative")
    condition = _condition_bytes(decision.condition_id)
    data = _calldata(
        "redeemPositions(address,bytes32,bytes32,uint256[])",
        ["address", "bytes32", "bytes32", "uint256[]"],
        [to_checksum_address(PUSD), ZERO_BYTES32, condition, INDEX_SETS],
    )
    call = DepositWalletCall(_ctf_adapter(neg_risk), "0", data)
    return _proposal("REDEEM", decision.condition_id, None, None, (call,))


def build_approval_proposal(condition_id: str) -> CtfProposal:
    """Build standard Polymarket approvals as calldata only; never submit them."""
    _condition_bytes(condition_id)
    calls: list[DepositWalletCall] = []
    for spender in REQUIRED_SPENDERS:
        checksum = to_checksum_address(spender)
        erc20 = _calldata("approve(address,uint256)", ["address", "uint256"],
                          [checksum, MAX_UINT256])
        erc1155 = _calldata("setApprovalForAll(address,bool)",
                            ["address", "bool"], [checksum, True])
        calls.append(DepositWalletCall(to_checksum_address(PUSD), "0", erc20))
        calls.append(DepositWalletCall(to_checksum_address(CTF), "0", erc1155))
    return _proposal("APPROVALS", condition_id, None, None, tuple(calls))


def build_adapter_approval_proposal(condition_id: str, *,
                                    neg_risk: bool) -> CtfProposal:
    """Approve only the current pUSD adapter selected by market routing."""
    _condition_bytes(condition_id)
    adapter = _ctf_adapter(neg_risk)
    erc20 = _calldata("approve(address,uint256)", ["address", "uint256"],
                      [adapter, MAX_UINT256])
    erc1155 = _calldata("setApprovalForAll(address,bool)",
                        ["address", "bool"], [adapter, True])
    calls = (
        DepositWalletCall(to_checksum_address(PUSD), "0", erc20),
        DepositWalletCall(to_checksum_address(CTF), "0", erc1155),
    )
    kind = "APPROVE_NEG_RISK_ADAPTER" if neg_risk else "APPROVE_CTF_ADAPTER"
    return _proposal(kind, condition_id, None, None, calls)


def build_collateral_approval_proposal(
        condition_id: str, *, spender: str = NEG_RISK_EXCHANGE) -> CtfProposal:
    """Build one idempotent pUSD approval call for an official spender."""
    _condition_bytes(condition_id)
    checksum = to_checksum_address(spender)
    if checksum not in tuple(to_checksum_address(value)
                             for value in REQUIRED_SPENDERS):
        raise RuntimeError("fail-closed: approval spender is not allowlisted")
    data = _calldata("approve(address,uint256)", ["address", "uint256"],
                     [checksum, MAX_UINT256])
    call = DepositWalletCall(to_checksum_address(PUSD), "0", data)
    return _proposal("APPROVE_PUSD", condition_id, None, None, (call,))


def check_allowances(response: Any, *, required_raw: int,
                     spenders: tuple[str, ...] = REQUIRED_SPENDERS) -> ApprovalCheck:
    if not isinstance(response, dict) or not isinstance(response.get("allowances"), dict):
        raise RuntimeError("fail-closed: malformed allowance response")
    if required_raw < 0:
        raise ValueError("required allowance cannot be negative")
    normalized: dict[str, Any] = {}
    for key, value in response["allowances"].items():
        if is_address(str(key)):
            normalized[to_checksum_address(str(key))] = value
    missing: list[str] = []
    malformed: list[str] = []
    for spender in spenders:
        checksum = to_checksum_address(spender)
        value = normalized.get(checksum)
        if value is None:
            missing.append(checksum)
            continue
        try:
            allowance = int(value)
        except (TypeError, ValueError):
            malformed.append(checksum)
            continue
        if allowance < required_raw:
            missing.append(checksum)
    return ApprovalCheck(not missing and not malformed, tuple(missing),
                         tuple(malformed), required_raw)


def shares_to_raw(shares: Any, *, max_shares: float = 20.0) -> int:
    try:
        value = Decimal(str(shares))
        cap = Decimal(str(max_shares))
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("invalid merge amount") from exc
    if not value.is_finite() or value <= 0 or cap <= 0 or value > cap:
        raise ValueError("merge amount is outside the owner-only cap")
    raw = value * (Decimal(10) ** PUSD_DECIMALS)
    if raw != raw.to_integral_value():
        raise ValueError("merge amount exceeds pUSD decimal precision")
    return int(raw)


def _ctf_adapter(neg_risk: bool) -> str:
    if not isinstance(neg_risk, bool):
        raise TypeError("neg_risk routing must be explicit")
    return to_checksum_address(
        NEG_RISK_CTF_COLLATERAL_ADAPTER if neg_risk
        else CTF_COLLATERAL_ADAPTER)


def _condition_bytes(condition_id: str) -> bytes:
    if (not isinstance(condition_id, str) or len(condition_id) != 66
            or not condition_id.startswith("0x")):
        raise ValueError("condition_id must be bytes32 hex")
    try:
        value = bytes.fromhex(condition_id[2:])
    except ValueError as exc:
        raise ValueError("condition_id must be bytes32 hex") from exc
    if len(value) != 32:
        raise ValueError("condition_id must be bytes32 hex")
    return value


def _calldata(signature: str, types: list[str], values: list[Any]) -> str:
    return "0x" + (keccak(text=signature)[:4] + encode(types, values)).hex()


def _proposal(kind: str, condition_id: str, amount_shares: float | None,
              amount_raw: int | None,
              calls: tuple[DepositWalletCall, ...]) -> CtfProposal:
    payload = [{"target": call.target.lower(), "value": call.value,
                "data": call.data.lower()} for call in calls]
    digest = hashlib.sha256(json.dumps(
        {"kind": kind, "condition_id": condition_id.lower(), "calls": payload},
        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    return CtfProposal(kind, condition_id, amount_shares, amount_raw, calls,
                       digest, False)
