import time

import pytest
from eth_account import Account
from sqlalchemy import select

from phase2.session_signer import (
    HostedSessionManager,
    SessionKeyVault,
    build_authorize_session_proposal,
    build_revoke_session_proposal,
    usd_to_raw,
    validate_ttl,
)
from phase2.store import Phase2Store, session_signers


OWNER_KEY = "0x" + "11" * 32
OWNER = Account.from_key(OWNER_KEY).address
WALLET = "0x" + "22" * 20
CHAT_ID = 12345
NOW = 2_000_000_000


class Chain:
    def __init__(self, *, valid_until=0, balance_raw=26_000_000, code=True):
        self.valid_until = valid_until
        self.balance_raw = balance_raw
        self.code = code

    def has_code(self, _wallet):
        return self.code

    def authorized_until(self, _wallet, _signer):
        return self.valid_until

    def pusd_balance(self, _wallet):
        return self.balance_raw


@pytest.fixture
def store(tmp_path):
    result = Phase2Store(f"sqlite+pysqlite:///{tmp_path / 'phase2.db'}")
    result.create_schema()
    return result


def manager(store, chain, vault=None, *, grant_submission_supported=True):
    return HostedSessionManager(
        owner_chat_id=CHAT_ID, owner_address=OWNER, wallet_address=WALLET,
        store=store, vault=vault or SessionKeyVault(
            SessionKeyVault.new_master_key()),
        chain=chain, clock=lambda: NOW,
        grant_submission_supported=grant_submission_supported,
    )


def test_vault_roundtrip_and_wrong_master_key_fail_closed():
    vault = SessionKeyVault(SessionKeyVault.new_master_key())
    generated = vault.generate()
    plaintext = vault.decrypt(
        generated.encrypted_private_key, generated.address)
    assert Account.from_key(plaintext).address == generated.address
    assert plaintext not in generated.encrypted_private_key
    with pytest.raises(RuntimeError, match="decryption failed"):
        SessionKeyVault(SessionKeyVault.new_master_key()).decrypt(
            generated.encrypted_private_key, generated.address)


def test_store_public_record_never_returns_ciphertext(store):
    generated = manager(store, Chain()).generate()
    assert "encrypted_private_key" not in generated
    with store.engine.begin() as conn:
        raw = conn.execute(select(session_signers)).mappings().one()
    assert raw["encrypted_private_key"].startswith("gAAAA")
    assert raw["state"] == "PENDING"


def test_active_signer_requires_ttl_key_wallet_code_and_balance_cap(store):
    chain = Chain(valid_until=NOW + 3600)
    subject = manager(store, chain)
    subject.generate(ttl_sec=3600, max_balance_usd=30)
    status = subject.status()
    assert status.trade_ready is True
    assert status.state == "ACTIVE"
    assert status.balance_usd == 26

    chain.balance_raw = 31_000_000
    blocked = subject.status()
    assert blocked.trade_ready is False
    assert "custody cap" in blocked.reason


def test_expired_or_undeployed_signer_is_never_ready(store):
    chain = Chain(valid_until=NOW + 60)
    subject = manager(store, chain)
    subject.generate()
    expired = subject.status()
    assert expired.trade_ready is False
    assert expired.state == "EXPIRED"

    chain.code = False
    absent = subject.status()
    assert absent.trade_ready is False
    assert "no code" in absent.reason


def test_rotation_requires_revoke_or_expiry(store):
    subject = manager(store, Chain())
    first = subject.generate()
    with pytest.raises(RuntimeError, match="revoke or expire"):
        subject.generate()
    store.mark_session_signer(CHAT_ID, "REVOKED")
    second = subject.generate()
    assert second["signer_address"] != first["signer_address"]


def test_authorize_and_revoke_calldata_target_wallet_itself():
    signer = Account.create().address
    authorize = build_authorize_session_proposal(
        WALLET, signer, NOW + 3600, now=NOW)
    revoke = build_revoke_session_proposal(WALLET, signer)
    assert authorize.kind == "SESSION_AUTHORIZE"
    assert revoke.kind == "SESSION_REVOKE"
    assert authorize.calls[0].target.lower() == WALLET.lower()
    assert revoke.calls[0].target.lower() == WALLET.lower()
    assert authorize.calls[0].data[:10] == "0x" + __import__(
        "eth_utils").keccak(text="authorizeSessionSigner(address,uint256)")[:4].hex()
    assert revoke.calls[0].data[:10] == "0x" + __import__(
        "eth_utils").keccak(text="revokeSessionSigner(address)")[:4].hex()


def test_authorize_updates_only_after_confirmed_matching_post_state(store, monkeypatch):
    chain = Chain()
    subject = manager(store, chain)
    row = subject.generate(ttl_sec=3600)

    def submit(proposal, now):
        assert proposal.kind == "SESSION_AUTHORIZE"
        assert now == NOW
        chain.valid_until = NOW + 3600

    monkeypatch.setattr(subject, "_submit", submit)
    status = subject.authorize()
    assert status.trade_ready is True
    assert status.authorized_until == NOW + 3600
    assert subject.private_key_for_signing().startswith("0x")
    assert row["signer_address"] == status.signer_address


def test_public_relayer_session_grant_is_disabled_fail_closed(store, monkeypatch):
    subject = manager(store, Chain(), grant_submission_supported=False)
    subject.generate(ttl_sec=3600)
    submitted = False

    def submit(*_args, **_kwargs):
        nonlocal submitted
        submitted = True

    monkeypatch.setattr(subject, "_submit", submit)
    with pytest.raises(RuntimeError, match="public relayer blocks"):
        subject.authorize()
    assert submitted is False
    assert store.get_session_signer(CHAT_ID)["state"] == "PENDING"


def test_authorize_never_submits_above_custody_cap(store, monkeypatch):
    chain = Chain(balance_raw=31_000_000)
    subject = manager(store, chain)
    subject.generate(max_balance_usd=30)
    submitted = False

    def submit(*_args, **_kwargs):
        nonlocal submitted
        submitted = True

    monkeypatch.setattr(subject, "_submit", submit)
    with pytest.raises(RuntimeError, match="custody cap"):
        subject.authorize()
    assert submitted is False


def test_revoke_fails_closed_when_chain_grant_survives(store, monkeypatch):
    chain = Chain(valid_until=NOW + 3600)
    subject = manager(store, chain)
    subject.generate()
    monkeypatch.setattr(subject, "_submit", lambda *_args, **_kwargs: None)
    with pytest.raises(RuntimeError, match="revoke post-state"):
        subject.revoke()
    assert store.get_session_signer(CHAT_ID)["state"] == "ERROR"


def test_policy_bounds_are_hard_limits():
    assert validate_ttl(900) == 900
    assert validate_ttl(86400) == 86400
    with pytest.raises(ValueError):
        validate_ttl(899)
    with pytest.raises(ValueError):
        validate_ttl(86401)
    assert usd_to_raw("30") == 30_000_000
    with pytest.raises(ValueError):
        usd_to_raw("1000.01")
