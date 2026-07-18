from types import SimpleNamespace

import pytest

from phase2.session_clob import build_session_clob_client, clob_preflight


SIGNER = "0x" + "11" * 20
WALLET = "0x" + "22" * 20


class Manager:
    def __init__(self, ready=True):
        self.ready = ready

    def status(self):
        return SimpleNamespace(
            trade_ready=self.ready, reason="not authorized",
            signer_address=SIGNER, wallet_address=WALLET)

    def private_key_for_signing(self):
        return "0x" + "33" * 32


class Signer:
    def address(self):
        return SIGNER


class Client:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.builder = SimpleNamespace(signer=Signer(), funder=kwargs["funder"])

    def get_balance_allowance(self, _params):
        return {"balance": "26000000", "allowances": {}}


def test_client_is_bound_to_user_deposit_wallet_and_session_key():
    client = build_session_clob_client(
        Manager(), host="https://clob.polymarket.com",
        api_key="key", api_secret="secret", api_passphrase="pass",
        client_factory=Client)
    assert client.kwargs["funder"] == WALLET
    assert client.kwargs["key"] == "0x" + "33" * 32
    assert int(client.kwargs["signature_type"]) == 3


def test_unready_session_never_builds_trading_client():
    with pytest.raises(RuntimeError, match="not ready"):
        build_session_clob_client(
            Manager(ready=False), host="host", api_key="key",
            api_secret="secret", api_passphrase="pass",
            client_factory=Client)


def test_preflight_is_authenticated_read_only_and_scoped():
    client = Client(funder=WALLET)
    result = clob_preflight(
        client, expected_signer=SIGNER, expected_wallet=WALLET)
    assert result.ready is True
    assert result.collateral_balance == 26


def test_preflight_rejects_wrong_account_binding():
    client = Client(funder=WALLET)
    with pytest.raises(RuntimeError, match="wallet mismatch"):
        clob_preflight(
            client, expected_signer=SIGNER,
            expected_wallet="0x" + "44" * 20)
