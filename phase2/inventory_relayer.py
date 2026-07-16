"""Owner-armed, paired-only inventory merge after stable reconciliation."""
from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import httpx
from eth_abi import encode
from eth_utils import is_address, keccak, to_checksum_address
from py_builder_relayer_client.models import TransactionType

from .ctf import (CTF, MAX_UINT256, PUSD, build_merge_proposal,
                  ctf_adapter, shares_to_raw)
from .relayer_payload import build_signed_batch, parse_nonce_response
from .relayer_submit import ARM_PREFIX, confirm_submission, submit_armed_batch


AUTO_MERGE_CONFIRMATION = "I_ACCEPT_AUTOMATED_PAIRED_MERGE"


@dataclass(frozen=True)
class OnchainInventory:
    pusd_raw: int
    yes_raw: int
    no_raw: int
    adapter_allowance_raw: int
    adapter_operator_approved: bool


@dataclass(frozen=True)
class MergeExecutionResult:
    status: str
    amount_raw: int
    transaction_id: str
    transaction_hash: str
    nonce: str


class PolygonInventorySource:
    def __init__(self, wallet: str, yes_token_id: str, no_token_id: str,
                 *, neg_risk: bool, rpc_url: str = "https://polygon.drpc.org",
                 http_client: Any | None = None):
        if not is_address(wallet):
            raise ValueError("inventory wallet must be an address")
        if not str(yes_token_id).isdigit() or not str(no_token_id).isdigit():
            raise ValueError("inventory token IDs must be unsigned integers")
        if str(yes_token_id) == str(no_token_id):
            raise ValueError("inventory token IDs must be distinct")
        self.wallet = to_checksum_address(wallet)
        self.yes_token_id = int(yes_token_id)
        self.no_token_id = int(no_token_id)
        self.adapter = ctf_adapter(neg_risk)
        self.rpc_url = rpc_url
        self.http_client = http_client

    def snapshot(self) -> OnchainInventory:
        return OnchainInventory(
            self._call(PUSD, "balanceOf(address)", ["address"], [self.wallet]),
            self._call(CTF, "balanceOf(address,uint256)",
                       ["address", "uint256"],
                       [self.wallet, self.yes_token_id]),
            self._call(CTF, "balanceOf(address,uint256)",
                       ["address", "uint256"],
                       [self.wallet, self.no_token_id]),
            self._call(PUSD, "allowance(address,address)",
                       ["address", "address"], [self.wallet, self.adapter]),
            bool(self._call(CTF, "isApprovedForAll(address,address)",
                            ["address", "address"],
                            [self.wallet, self.adapter])),
        )

    def _call(self, to: str, signature: str, types: list[str],
              values: list[Any]) -> int:
        data = "0x" + (keccak(text=signature)[:4]
                       + encode(types, values)).hex()
        payload = {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                   "params": [{"to": to, "data": data}, "latest"]}
        client = self.http_client or httpx
        response = client.post(self.rpc_url, json=payload, timeout=20)
        response.raise_for_status()
        body = response.json()
        if (not isinstance(body, dict) or body.get("error") is not None
                or not isinstance(body.get("result"), str)):
            raise RuntimeError("fail-closed: malformed Polygon RPC response")
        try:
            return int(body["result"], 16)
        except ValueError as exc:
            raise RuntimeError(
                "fail-closed: malformed Polygon RPC result") from exc


class PairedMergeExecutor:
    def __init__(self, *, store: Any, signer: Any, relayer: Any,
                 inventory_source: Any, owner: str, wallet: str,
                 neg_risk: bool, confirmation: str,
                 max_merge_shares: float = 20.0,
                 clock: Any = time.time):
        if confirmation != AUTO_MERGE_CONFIRMATION:
            raise ValueError("paired auto-merge requires exact confirmation")
        if not is_address(owner) or not is_address(wallet):
            raise ValueError("paired auto-merge owner/wallet must be addresses")
        ctf_adapter(neg_risk)
        if max_merge_shares <= 0 or max_merge_shares > 20:
            raise ValueError("paired auto-merge cap must be in (0,20]")
        self.store = store
        self.signer = signer
        self.relayer = relayer
        self.inventory_source = inventory_source
        self.owner = to_checksum_address(owner)
        self.wallet = to_checksum_address(wallet)
        self.neg_risk = neg_risk
        self.max_merge_shares = max_merge_shares
        self.clock = clock

    def execute(self, decision: Any, *, stable_snapshots: int
                ) -> MergeExecutionResult | None:
        if decision.state != "PAIRED" or decision.action != "PROPOSE_MERGE":
            return None
        if stable_snapshots < 2:
            raise RuntimeError("fail-closed: paired inventory is not stable")
        if (decision.auto_execute is not False or decision.excess_shares != 0
                or decision.yes_shares != decision.no_shares):
            raise RuntimeError("fail-closed: paired decision is inconsistent")
        amount_raw = shares_to_raw(
            decision.paired_shares, max_shares=self.max_merge_shares)
        proposal = build_merge_proposal(
            decision, neg_risk=self.neg_risk,
            max_shares=self.max_merge_shares)
        if self.store.has_unresolved_relayer_submission(proposal.digest):
            raise RuntimeError(
                "fail-closed: merge proposal has unresolved submission")

        before = self.inventory_source.snapshot()
        if (before.yes_raw != amount_raw or before.no_raw != amount_raw
                or before.adapter_allowance_raw < amount_raw
                or before.adapter_operator_approved is not True):
            raise RuntimeError(
                "fail-closed: on-chain inventory/approval mismatch")
        nonce = parse_nonce_response(self.relayer.get_nonce(
            self.signer.address(), TransactionType.WALLET.value))
        now = int(self.clock())
        batch = build_signed_batch(
            proposal, self.signer, self.wallet, nonce, now + 600,
            expected_owner=self.owner, now=now)
        self.store.record_ctf_proposal(proposal)
        self.store.record_signed_batch(batch)
        receipt = submit_armed_batch(
            batch, client=self.relayer, store=self.store,
            expected_fingerprint=batch.fingerprint,
            arm_token=f"{ARM_PREFIX}{batch.fingerprint}",
            expected_owner=self.owner, expected_wallet=self.wallet,
            current_nonce=nonce, now=now)
        confirmed = confirm_submission(
            receipt, client=self.relayer, store=self.store, max_polls=30)
        after = self.inventory_source.snapshot()
        if (after.yes_raw != 0 or after.no_raw != 0
                or after.pusd_raw != before.pusd_raw + amount_raw):
            raise RuntimeError(
                "fail-closed: confirmed merge post-state mismatch")
        return MergeExecutionResult(
            confirmed.status, amount_raw, confirmed.transaction_id,
            confirmed.transaction_hash, nonce)
