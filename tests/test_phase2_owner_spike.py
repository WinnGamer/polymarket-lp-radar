from argparse import Namespace

import pytest

from phase2.owner_spike import (DEFAULT_HARD_CAP_USD, DEFAULT_HARD_MAX_SHARES,
                                LIVE_CONFIRMATION, OwnerSpikeConfig,
                                _local_owner_key_from_env,
                                assert_geoblock_allowed, assert_market_routing,
                                cancel_order_by_id, cancel_spike_order, _client)


def cfg(**changes):
    values = dict(
        mode="inspect", host="https://clob.polymarket.com", chain_id=137,
        private_key="", api_key="", api_secret="", api_passphrase="",
        deposit_wallet="", builder_code="", token_id="", price=0.01,
        size=5, max_notional_usd=DEFAULT_HARD_CAP_USD, confirmation="",
        neg_risk=False, signer_backend="local",
    )
    values.update(changes)
    return OwnerSpikeConfig(**values)


def auth_cfg(**changes):
    values = dict(
        mode="auth", private_key="11" * 32, api_key="key",
        api_secret="secret", api_passphrase="passphrase",
        deposit_wallet="0x" + "22" * 20,
        builder_code="0x" + "33" * 32,
    )
    values.update(changes)
    return cfg(**values)


def test_inspect_needs_no_secrets():
    cfg().validate()


def test_auth_requires_signer_and_l2_credentials():
    with pytest.raises(ValueError, match="PHASE2_OWNER_PRIVATE_KEY"):
        cfg(mode="auth").validate()


def test_auth_accepts_well_formed_owner_config():
    auth_cfg().validate()


def test_turnkey_auth_does_not_require_local_owner_key():
    auth_cfg(private_key="", signer_backend="turnkey").validate()


def test_local_owner_key_reads_only_a_private_absolute_file(tmp_path, monkeypatch):
    key_file = tmp_path / "owner.key"
    key_file.write_text("0x" + "1" * 64, encoding="utf-8")
    if __import__("os").name != "nt":
        key_file.chmod(0o600)
    monkeypatch.delenv("PHASE2_OWNER_PRIVATE_KEY", raising=False)
    monkeypatch.setenv("PHASE2_OWNER_PRIVATE_KEY_FILE", str(key_file))
    assert _local_owner_key_from_env() == "0x" + "1" * 64


def test_local_owner_key_rejects_env_and_file_together(tmp_path, monkeypatch):
    key_file = tmp_path / "owner.key"
    key_file.write_text("0x" + "1" * 64, encoding="utf-8")
    if __import__("os").name != "nt":
        key_file.chmod(0o600)
    monkeypatch.setenv("PHASE2_OWNER_PRIVATE_KEY", "0x" + "2" * 64)
    monkeypatch.setenv("PHASE2_OWNER_PRIVATE_KEY_FILE", str(key_file))
    with pytest.raises(ValueError, match="exactly one"):
        _local_owner_key_from_env()


def test_local_owner_key_must_match_configured_eoa():
    value = auth_cfg(owner_eoa="0x" + "2" * 40)
    with pytest.raises(ValueError, match="does not match"):
        value.validate()


def test_safe_wallet_selects_signature_type_two():
    value = auth_cfg(wallet_kind="safe")
    value.validate()
    assert value.signature_type == 2


def test_unknown_wallet_kind_fails_closed():
    with pytest.raises(ValueError, match="WALLET_KIND"):
        auth_cfg(wallet_kind="proxy").validate()


def test_unknown_signer_backend_fails_closed():
    with pytest.raises(ValueError, match="SIGNER_BACKEND"):
        auth_cfg(signer_backend="unknown").validate()


def test_client_uses_turnkey_without_local_owner_key(monkeypatch):
    from phase2 import turnkey_signer

    class TurnkeyConfig:
        deposit_wallet = "0x" + "22" * 20

        def validate(self):
            return None

    monkeypatch.setattr(
        turnkey_signer.TurnkeySignerConfig, "from_env",
        classmethod(lambda _cls: TurnkeyConfig()))
    captured = {}

    def build(config, **kwargs):
        captured.update(config=config, **kwargs)
        return "turnkey-client"

    monkeypatch.setattr(turnkey_signer, "build_turnkey_clob_client", build)
    config = auth_cfg(private_key="", signer_backend="turnkey")
    assert _client(config) == "turnkey-client"
    assert captured["api_key"] == "key"
    assert captured["builder_code"] == config.builder_code


def test_turnkey_client_rejects_deposit_wallet_mismatch(monkeypatch):
    from phase2 import turnkey_signer

    class TurnkeyConfig:
        deposit_wallet = "0x" + "44" * 20

        def validate(self):
            return None

    monkeypatch.setattr(
        turnkey_signer.TurnkeySignerConfig, "from_env",
        classmethod(lambda _cls: TurnkeyConfig()))
    with pytest.raises(RuntimeError, match="Wallet mismatch"):
        _client(auth_cfg(private_key="", signer_backend="turnkey"))


def test_live_requires_explicit_confirmation():
    with pytest.raises(ValueError, match="confirmation"):
        auth_cfg(mode="live", token_id="123").validate()


def test_live_rejects_order_above_hard_cap():
    with pytest.raises(ValueError, match="exceeds"):
        auth_cfg(mode="live", token_id="123", price=0.99, size=21,
                 confirmation=LIVE_CONFIRMATION).validate()


def test_live_accepts_exact_decimal_hard_cap_boundary():
    auth_cfg(mode="live", token_id="123", price=0.68, size=20,
             max_notional_usd=13.60,
             confirmation=LIVE_CONFIRMATION).validate()


def test_live_rejects_more_than_twenty_shares():
    with pytest.raises(ValueError, match="shares"):
        auth_cfg(mode="live", token_id="123", price=0.1,
                 size=DEFAULT_HARD_MAX_SHARES + 1,
                 confirmation=LIVE_CONFIRMATION).validate()


def test_hard_cap_cannot_be_raised_from_environment():
    with pytest.raises(ValueError, match="hard cap"):
        cfg(max_notional_usd=DEFAULT_HARD_CAP_USD + 1).validate()


def test_neg_risk_is_explicit_and_defaults_off():
    assert auth_cfg(mode="live", token_id="123",
                    confirmation=LIVE_CONFIRMATION).neg_risk is False
    assert auth_cfg(mode="live", token_id="123", neg_risk=True,
                    confirmation=LIVE_CONFIRMATION).neg_risk is True


@pytest.mark.parametrize("configured,live", [(False, True), (True, False)])
def test_routing_mismatch_fails_closed(configured, live):
    with pytest.raises(RuntimeError, match="fail-closed"):
        assert_market_routing(configured, live)


@pytest.mark.parametrize("value", [False, True])
def test_routing_match_is_accepted(value):
    assert_market_routing(value, value)


def test_geoblock_must_explicitly_allow_trading():
    assert assert_geoblock_allowed(
        {"blocked": False, "country": "FI", "region": "15"}) == ("FI", "15")


@pytest.mark.parametrize("payload", [
    {"blocked": True, "country": "DE", "region": "HE"},
    {},
    {"country": "FI"},
    None,
])
def test_geoblock_fails_closed(payload):
    with pytest.raises(RuntimeError, match="geoblock"):
        assert_geoblock_allowed(payload)


def test_cancel_order_uses_v2_typed_payload():
    class Payload:
        def __init__(self, orderID):
            self.orderID = orderID

    class Client:
        received = None

        def cancel_order(self, payload):
            self.received = payload
            return {"canceled": True}

    client = Client()
    assert cancel_order_by_id(client, "0xabc", Payload) == {"canceled": True}
    assert isinstance(client.received, Payload)
    assert client.received.orderID == "0xabc"


def test_targeted_spike_cleanup_never_falls_back_to_cancel_all():
    class Client:
        cancel_all_called = False

        def cancel_order(self, _payload):
            raise ConnectionError("network interrupted")

        def cancel_all(self):
            self.cancel_all_called = True

    class Payload:
        def __init__(self, orderID):
            self.orderID = orderID

    client = Client()
    with pytest.raises(RuntimeError, match="no account-wide cancellation"):
        cancel_spike_order(client, "0xabc", Payload)
    assert client.cancel_all_called is False
