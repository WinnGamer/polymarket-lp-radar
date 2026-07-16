"""One-shot owner-armed submission of a previously verified relayer payload."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from py_builder_relayer_client.endpoints import SUBMIT_TRANSACTION
from py_builder_relayer_client.exceptions import RelayerApiException
from py_builder_relayer_client.http_helpers.helpers import POST
from py_builder_relayer_client.models import RelayerTransactionState

from .relayer_payload import SignedBatch, validated_request_for_submit


ARM_PREFIX = "OWNER_SUBMIT:"


@dataclass(frozen=True)
class SubmissionReceipt:
    fingerprint: str
    transaction_id: str
    transaction_hash: str
    status: str


def submit_armed_batch(
        batch: SignedBatch, *, client: Any, store: Any,
        expected_fingerprint: str, arm_token: str, expected_owner: str,
        expected_wallet: str, current_nonce: Any,
        now: float | None = None) -> SubmissionReceipt:
    """Persist intent and perform exactly one POST of the verified request."""
    if arm_token != f"{ARM_PREFIX}{expected_fingerprint}":
        raise RuntimeError("fail-closed: owner submit token mismatch")
    raw = validated_request_for_submit(
        batch, expected_fingerprint=expected_fingerprint,
        expected_owner=expected_owner, expected_wallet=expected_wallet,
        current_nonce=current_nonce, now=now,
    )
    store.register_relayer_submission_intent(batch)
    try:
        response = client._post_request(POST, SUBMIT_TRANSACTION, raw)
    except Exception as exc:
        status = ("REJECTED" if isinstance(exc, RelayerApiException)
                  and exc.status_code == 400 else "UNKNOWN")
        store.mark_relayer_submission(batch.fingerprint, status)
        raise
    if not isinstance(response, dict):
        store.mark_relayer_submission(batch.fingerprint, "UNKNOWN")
        raise RuntimeError("fail-closed: malformed relayer submit response")
    transaction_id = str(response.get("transactionID") or "")
    transaction_hash = str(response.get("transactionHash") or "")
    if not transaction_id:
        store.mark_relayer_submission(batch.fingerprint, "UNKNOWN",
                                      transaction_hash=transaction_hash)
        raise RuntimeError("fail-closed: relayer did not return transaction ID")
    store.mark_relayer_submission(
        batch.fingerprint, "ACCEPTED", transaction_id=transaction_id,
        transaction_hash=transaction_hash)
    return SubmissionReceipt(batch.fingerprint, transaction_id,
                             transaction_hash, "ACCEPTED")


def confirm_submission(receipt: SubmissionReceipt, *, client: Any,
                       store: Any, max_polls: int = 30) -> SubmissionReceipt:
    """Poll to a mined/confirmed state and durably close the one-shot intent."""
    transaction = client.poll_until_state(
        transaction_id=receipt.transaction_id,
        states=[RelayerTransactionState.STATE_CONFIRMED.value],
        fail_state=RelayerTransactionState.STATE_FAILED.value,
        max_polls=max_polls,
    )
    if not transaction:
        store.mark_relayer_submission(
            receipt.fingerprint, "UNKNOWN",
            transaction_id=receipt.transaction_id,
            transaction_hash=receipt.transaction_hash)
        raise RuntimeError("fail-closed: relayer transaction was not confirmed")
    transaction_hash = str(transaction.get("transactionHash")
                           or receipt.transaction_hash or "")
    store.mark_relayer_submission(
        receipt.fingerprint, "CONFIRMED",
        transaction_id=receipt.transaction_id,
        transaction_hash=transaction_hash)
    return SubmissionReceipt(receipt.fingerprint, receipt.transaction_id,
                             transaction_hash, "CONFIRMED")
