import pytest
from py_builder_relayer_client.exceptions import RelayerApiException
from py_builder_relayer_client.signer import Signer
from sqlalchemy import select

from phase2.ctf import build_collateral_approval_proposal
from phase2.relayer_payload import build_signed_batch
from phase2.relayer_submit import (ARM_PREFIX, confirm_submission,
                                   submit_armed_batch)
from phase2.store import Phase2Store, relayer_submissions


CONDITION = "0x" + "a" * 64
PRIVATE_KEY = "0x" + "1" * 64
WALLET = "0x" + "2" * 40
NOW = 1_000


class Client:
    def __init__(self, *, error=None):
        self.error = error
        self.posts = []

    def _post_request(self, method, path, body):
        self.posts.append((method, path, body))
        if self.error:
            raise self.error
        return {"transactionID": "tx-1", "transactionHash": "0xabc"}

    def poll_until_state(self, **_kwargs):
        return {"state": "STATE_CONFIRMED", "transactionHash": "0xdef"}


@pytest.fixture
def prepared(tmp_path):
    signer = Signer(PRIVATE_KEY, 137)
    proposal = build_collateral_approval_proposal(CONDITION)
    batch = build_signed_batch(
        proposal, signer, WALLET, 1, NOW + 600,
        expected_owner=signer.address(), now=NOW)
    store = Phase2Store(f"sqlite+pysqlite:///{tmp_path / 'submit.db'}")
    store.create_schema()
    store.record_signed_batch(batch)
    return signer, batch, store


def submit(prepared, client):
    signer, batch, store = prepared
    return submit_armed_batch(
        batch, client=client, store=store,
        expected_fingerprint=batch.fingerprint,
        arm_token=f"{ARM_PREFIX}{batch.fingerprint}",
        expected_owner=signer.address(), expected_wallet=WALLET,
        current_nonce=1, now=NOW)


def test_exact_verified_request_is_claimed_submitted_and_confirmed(prepared):
    client = Client()
    receipt = submit(prepared, client)
    assert receipt.status == "ACCEPTED"
    assert len(client.posts) == 1
    raw = client.posts[0][2]
    assert raw["type"] == "WALLET"
    assert raw["depositWalletParams"]["depositWallet"] == WALLET

    confirmed = confirm_submission(
        receipt, client=client, store=prepared[2], max_polls=1)
    assert confirmed.status == "CONFIRMED"
    with prepared[2].engine.begin() as conn:
        row = conn.execute(select(relayer_submissions)).mappings().one()
    assert row["status"] == "CONFIRMED"
    assert row["transaction_id"] == "tx-1"
    assert row["transaction_hash"] == "0xdef"
    with pytest.raises(RuntimeError, match="invalid.*transition"):
        prepared[2].mark_relayer_submission(
            prepared[1].fingerprint, "UNKNOWN")

    with pytest.raises(RuntimeError, match="already claimed"):
        submit(prepared, client)
    assert len(client.posts) == 1


def test_wrong_arm_or_nonce_never_posts(prepared):
    signer, batch, store = prepared
    client = Client()
    with pytest.raises(RuntimeError, match="submit token"):
        submit_armed_batch(
            batch, client=client, store=store,
            expected_fingerprint=batch.fingerprint, arm_token="wrong",
            expected_owner=signer.address(), expected_wallet=WALLET,
            current_nonce=1, now=NOW)
    with pytest.raises(RuntimeError, match="routing mismatch"):
        submit_armed_batch(
            batch, client=client, store=store,
            expected_fingerprint=batch.fingerprint,
            arm_token=f"{ARM_PREFIX}{batch.fingerprint}",
            expected_owner=signer.address(), expected_wallet=WALLET,
            current_nonce=2, now=NOW)
    assert client.posts == []


def test_ambiguous_post_is_durable_unknown_and_cannot_retry(prepared):
    client = Client(error=OSError("ambiguous network failure"))
    with pytest.raises(OSError, match="ambiguous"):
        submit(prepared, client)
    with prepared[2].engine.begin() as conn:
        row = conn.execute(select(relayer_submissions)).mappings().one()
    assert row["status"] == "UNKNOWN"
    with pytest.raises(RuntimeError, match="already claimed"):
        submit(prepared, client)
    assert len(client.posts) == 1


def test_explicit_http_400_is_durable_rejected(prepared):
    error = RelayerApiException(error_msg="deadline too soon")
    error.status_code = 400
    client = Client(error=error)
    with pytest.raises(RelayerApiException):
        submit(prepared, client)
    with prepared[2].engine.begin() as conn:
        row = conn.execute(select(relayer_submissions)).mappings().one()
    assert row["status"] == "REJECTED"
