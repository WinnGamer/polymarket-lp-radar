from dataclasses import replace
from types import SimpleNamespace

import pytest
from py_builder_relayer_client.signer import Signer
from sqlalchemy import select

from phase2.ctf import build_merge_proposal
from phase2.relayer_payload import build_signed_batch, parse_nonce_response
from phase2.store import Phase2Store, relayer_payloads


CONDITION = "0x" + "a" * 64
PRIVATE_KEY = "0x" + "1" * 64
WALLET = "0x" + "2" * 40
NOW = 1_000


def proposal():
    return build_merge_proposal(SimpleNamespace(
        condition_id=CONDITION, action="PROPOSE_MERGE", paired_shares=5),
        neg_risk=False)


def signed_batch():
    signer = Signer(PRIVATE_KEY, 137)
    return build_signed_batch(
        proposal(), signer, WALLET, 1, NOW + 300,
        expected_owner=signer.address(), now=NOW,
    )


def test_offline_batch_uses_official_signing_and_recovers_owner():
    batch = signed_batch()
    public = batch.public_dict()

    assert batch.verified is True
    assert batch.from_address == Signer(PRIVATE_KEY, 137).address()
    assert public["signature_redacted"] is True
    assert public["status"] == "OFFLINE_SIGNED"
    assert "signature" not in public
    assert "request" not in public
    assert "request=" not in repr(batch)
    assert len(batch.fingerprint) == len(batch.signature_digest) == 64


def test_signing_is_fail_closed_for_owner_proposal_and_deadline():
    signer = Signer(PRIVATE_KEY, 137)
    with pytest.raises(RuntimeError, match="expected owner is required"):
        build_signed_batch(proposal(), signer, WALLET, 1, NOW + 300, now=NOW)
    with pytest.raises(RuntimeError, match="expected owner"):
        build_signed_batch(proposal(), signer, WALLET, 1, NOW + 300,
                           expected_owner="0x" + "3" * 40, now=NOW)
    with pytest.raises(ValueError, match="bounded"):
        build_signed_batch(proposal(), signer, WALLET, 1, NOW + 29,
                           expected_owner=signer.address(), now=NOW)
    with pytest.raises(ValueError, match="bounded"):
        build_signed_batch(proposal(), signer, WALLET, 1, NOW + 901,
                           expected_owner=signer.address(), now=NOW)
    executable = replace(proposal(), auto_execute=True)
    with pytest.raises(RuntimeError, match="non-executable"):
        build_signed_batch(executable, signer, WALLET, 1, NOW + 300,
                           expected_owner=signer.address(), now=NOW)


@pytest.mark.parametrize("response", [None, {}, {"nonce": -1}, {"nonce": "x"}])
def test_nonce_response_is_validated(response):
    with pytest.raises((RuntimeError, ValueError), match="nonce"):
        parse_nonce_response(response)
    assert parse_nonce_response({"nonce": "001"}) == "1"


def test_store_persists_only_redacted_fingerprint(tmp_path):
    store = Phase2Store(f"sqlite+pysqlite:///{tmp_path / 'signed.db'}")
    store.create_schema()
    batch = signed_batch()
    store.record_signed_batch(batch)
    store.record_signed_batch(batch)

    with store.engine.begin() as conn:
        rows = conn.execute(select(relayer_payloads)).mappings().all()
    assert len(rows) == 1
    row = dict(rows[0])
    assert row["fingerprint"] == batch.fingerprint
    assert row["verified"] is True
    assert row["status"] == "OFFLINE_SIGNED"
    assert "signature" not in row
    assert "request" not in row

    with pytest.raises(RuntimeError, match="unverified"):
        store.record_signed_batch(replace(batch, verified=False))


def test_offline_module_has_no_submission_client_or_method():
    import phase2.relayer_payload as module

    source_names = set(vars(module))
    assert "RelayClient" not in source_names
    assert not any(name.startswith(("submit", "execute")) for name in source_names)
