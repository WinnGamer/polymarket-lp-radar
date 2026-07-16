"""Offline Deposit Wallet batch signing and redacted verification fingerprints."""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass, field
from typing import Any

from eth_account import Account
from eth_account.messages import encode_typed_data
from eth_utils import is_address, to_checksum_address
from py_builder_relayer_client.builder.deposit_wallet import (
    DEPOSIT_WALLET_DOMAIN_NAME, DEPOSIT_WALLET_DOMAIN_VERSION,
    DEPOSIT_WALLET_TYPES, build_deposit_wallet_batch_request,
)
from py_builder_relayer_client.models import DepositWalletTransactionArgs
from py_builder_relayer_client.models import DepositWalletCall


CHAIN_ID = 137


@dataclass(frozen=True)
class SignedBatch:
    proposal_digest: str
    condition_id: str
    kind: str
    from_address: str
    wallet_address: str
    nonce: str
    deadline: str
    calls_digest: str
    signature_digest: str
    fingerprint: str
    verified: bool
    request: Any = field(repr=False, compare=False)

    def public_dict(self) -> dict[str, Any]:
        return {
            "proposal_digest": self.proposal_digest,
            "condition_id": self.condition_id, "kind": self.kind,
            "from_address": self.from_address,
            "wallet_address": self.wallet_address,
            "nonce": self.nonce, "deadline": self.deadline,
            "calls_digest": self.calls_digest,
            "signature_digest": self.signature_digest,
            "fingerprint": self.fingerprint, "verified": self.verified,
            "status": "OFFLINE_SIGNED", "signature_redacted": True,
        }


def build_signed_batch(proposal: Any, signer: Any, wallet_address: str,
                       nonce: Any, deadline: Any, *,
                       expected_owner: str = "", now: float | None = None,
                       min_ttl_sec: int = 30,
                       max_ttl_sec: int = 900) -> SignedBatch:
    """Sign locally with the official SDK, recover signer, and redact output."""
    if proposal.auto_execute is not False or not proposal.calls:
        raise RuntimeError("fail-closed: only non-executable proposals can be signed")
    wallet = _address(wallet_address, "deposit wallet")
    owner = _address(signer.address(), "signer")
    if not expected_owner:
        raise RuntimeError("fail-closed: expected owner is required")
    if owner != _address(expected_owner, "expected owner"):
        raise RuntimeError("fail-closed: signer does not match expected owner")
    nonce_str = _uint_string(nonce, "nonce")
    deadline_str = _uint_string(deadline, "deadline")
    current = int(time.time() if now is None else now)
    ttl = int(deadline_str) - current
    if ttl < min_ttl_sec or ttl > max_ttl_sec:
        raise ValueError("deadline is outside the bounded signing window")

    args = DepositWalletTransactionArgs(
        from_address=owner, chain_id=CHAIN_ID, wallet_address=wallet,
        nonce=nonce_str, deadline=deadline_str, calls=list(proposal.calls),
    )
    from py_builder_relayer_client.config import get_contract_config
    request = build_deposit_wallet_batch_request(
        signer, args, get_contract_config(CHAIN_ID))
    raw = request.to_dict()
    signature = str(raw.get("signature") or "")
    if not signature.startswith("0x") or len(signature) != 132:
        raise RuntimeError("fail-closed: malformed Deposit Wallet signature")

    full_message = _typed_message(wallet, nonce_str, deadline_str,
                                  list(proposal.calls))
    recovered = to_checksum_address(Account.recover_message(
        encode_typed_data(full_message=full_message), signature=signature))
    verified = recovered == owner
    if not verified:
        raise RuntimeError("fail-closed: Deposit Wallet signature recovery failed")

    calls_payload = [call.to_dict() for call in proposal.calls]
    calls_digest = _digest(calls_payload)
    signature_digest = hashlib.sha256(bytes.fromhex(signature[2:])).hexdigest()
    fingerprint = _digest({
        "proposal_digest": proposal.digest, "condition_id": proposal.condition_id,
        "kind": proposal.kind, "from": owner, "wallet": wallet,
        "nonce": nonce_str, "deadline": deadline_str,
        "calls_digest": calls_digest, "signature_digest": signature_digest,
    })
    return SignedBatch(
        proposal.digest, proposal.condition_id, proposal.kind, owner, wallet,
        nonce_str, deadline_str, calls_digest, signature_digest, fingerprint,
        True, request)


def parse_nonce_response(response: Any) -> str:
    if not isinstance(response, dict) or "nonce" not in response:
        raise RuntimeError("fail-closed: malformed relayer nonce response")
    return _uint_string(response["nonce"], "nonce")


def validated_request_for_submit(
        batch: SignedBatch, *, expected_fingerprint: str,
        expected_owner: str, expected_wallet: str, current_nonce: Any,
        now: float | None = None, min_ttl_sec: int = 540,
        max_ttl_sec: int = 900) -> dict[str, Any]:
    """Re-verify the in-memory SDK request immediately before submission."""
    if batch.verified is not True:
        raise RuntimeError("fail-closed: batch is not verified")
    if not hmac.compare_digest(batch.fingerprint, str(expected_fingerprint)):
        raise RuntimeError("fail-closed: armed fingerprint mismatch")
    owner = _address(expected_owner, "expected owner")
    wallet = _address(expected_wallet, "expected wallet")
    nonce = _uint_string(current_nonce, "current nonce")
    current = int(time.time() if now is None else now)
    ttl = int(batch.deadline) - current
    if ttl < min_ttl_sec or ttl > max_ttl_sec:
        raise RuntimeError("fail-closed: signed batch deadline is not submit-safe")

    raw = batch.request.to_dict()
    params = raw.get("depositWalletParams")
    calls_raw = params.get("calls") if isinstance(params, dict) else None
    if (raw.get("type") != "WALLET" or not isinstance(calls_raw, list)
            or not calls_raw):
        raise RuntimeError("fail-closed: malformed signed WALLET request")
    from py_builder_relayer_client.config import get_contract_config
    factory = _address(get_contract_config(CHAIN_ID).deposit_wallet_factory,
                       "deposit wallet factory")
    if (_address(raw.get("from"), "request owner") != owner
            or _address(raw.get("to"), "request target") != factory
            or _address(params.get("depositWallet"), "request wallet") != wallet
            or _uint_string(raw.get("nonce"), "request nonce") != nonce
            or _uint_string(params.get("deadline"), "request deadline")
            != batch.deadline):
        raise RuntimeError("fail-closed: signed request routing mismatch")
    if batch.from_address != owner or batch.wallet_address != wallet:
        raise RuntimeError("fail-closed: signed batch identity mismatch")

    calls: list[DepositWalletCall] = []
    for call in calls_raw:
        if not isinstance(call, dict):
            raise RuntimeError("fail-closed: malformed Deposit Wallet call")
        target = _address(call.get("target"), "call target")
        value = _uint_string(call.get("value"), "call value")
        data = str(call.get("data") or "")
        if not data.startswith("0x"):
            raise RuntimeError("fail-closed: malformed Deposit Wallet calldata")
        try:
            bytes.fromhex(data[2:])
        except ValueError as exc:
            raise RuntimeError(
                "fail-closed: malformed Deposit Wallet calldata") from exc
        calls.append(DepositWalletCall(target, value, data))

    signature = str(raw.get("signature") or "")
    if not signature.startswith("0x") or len(signature) != 132:
        raise RuntimeError("fail-closed: malformed Deposit Wallet signature")
    recovered = to_checksum_address(Account.recover_message(
        encode_typed_data(full_message=_typed_message(
            wallet, nonce, batch.deadline, calls)), signature=signature))
    calls_digest = _digest([call.to_dict() for call in calls])
    signature_digest = hashlib.sha256(bytes.fromhex(signature[2:])).hexdigest()
    fingerprint = _digest({
        "proposal_digest": batch.proposal_digest,
        "condition_id": batch.condition_id, "kind": batch.kind,
        "from": owner, "wallet": wallet, "nonce": nonce,
        "deadline": batch.deadline, "calls_digest": calls_digest,
        "signature_digest": signature_digest,
    })
    checks = (
        recovered == owner,
        calls_digest == batch.calls_digest,
        signature_digest == batch.signature_digest,
        hmac.compare_digest(fingerprint, batch.fingerprint),
    )
    if not all(checks):
        raise RuntimeError("fail-closed: signed request verification failed")
    return raw


def _typed_message(wallet: str, nonce: str, deadline: str,
                   calls: list[Any]) -> dict[str, Any]:
    return {
        "primaryType": "Batch", "types": DEPOSIT_WALLET_TYPES,
        "domain": {
            "name": DEPOSIT_WALLET_DOMAIN_NAME,
            "version": DEPOSIT_WALLET_DOMAIN_VERSION,
            "chainId": CHAIN_ID, "verifyingContract": wallet,
        },
        "message": {
            "wallet": wallet, "nonce": int(nonce), "deadline": int(deadline),
            "calls": [{"target": call.target, "value": int(call.value),
                       "data": call.data} for call in calls],
        },
    }


def _address(value: Any, name: str) -> str:
    if not is_address(str(value)):
        raise ValueError(f"{name} must be an address")
    return to_checksum_address(str(value))


def _uint_string(value: Any, name: str) -> str:
    text = str(value)
    if not text.isdigit() or int(text) < 0 or int(text) >= 2**256:
        raise ValueError(f"{name} must be an unsigned integer")
    return str(int(text))


def _digest(value: Any) -> str:
    return hashlib.sha256(json.dumps(
        value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
