import pytest
from eth_account import Account

from phase2.bridge_withdraw import ExactTurnkeyRelayerSigner, transfer_calldata


RECIPIENT = "0x" + "12" * 20


def test_transfer_calldata_is_exact_erc20_transfer():
    assert transfer_calldata(RECIPIENT, 26_000_000) == (
        "0xa9059cbb" + ("12" * 20).zfill(64) + f"{26_000_000:064x}")


@pytest.mark.parametrize("amount", [0, 26_000_001])
def test_transfer_calldata_rejects_amount_outside_test_wallet_cap(amount):
    with pytest.raises(ValueError, match="between 1 and 26"):
        transfer_calldata(RECIPIENT, amount)


def test_dynamic_relayer_nonce_signing_still_uses_turnkey_boundary():
    class Api:
        def __init__(self):
            self.digest = ""

        def sign_digest(self, digest):
            self.digest = digest
            return "signature"

    api = Api()
    signer = ExactTurnkeyRelayerSigner(
        Account.create().address, expected_digest="old", api=api,
        allow_relayer_nonce=True)
    assert signer.sign_eip712_struct_hash("0x" + "ab" * 32) == "signature"
    assert len(api.digest) == 64


def test_deposit_wallet_batch_signing_uses_turnkey_boundary():
    class Api:
        digest = ""

        def sign_digest(self, digest):
            self.digest = digest
            return "signature"

    api = Api()
    signer = ExactTurnkeyRelayerSigner(Account.create().address, api=api)
    wallet = "0x" + "34" * 20
    typed_data = {
        "primaryType": "Batch",
        "types": {
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
            "Call": [
                {"name": "target", "type": "address"},
                {"name": "value", "type": "uint256"},
                {"name": "data", "type": "bytes"},
            ],
            "Batch": [
                {"name": "wallet", "type": "address"},
                {"name": "nonce", "type": "uint256"},
                {"name": "deadline", "type": "uint256"},
                {"name": "calls", "type": "Call[]"},
            ],
        },
        "domain": {
            "name": "DepositWallet", "version": "1", "chainId": 137,
            "verifyingContract": wallet,
        },
        "message": {
            "wallet": wallet, "nonce": 0, "deadline": 1,
            "calls": [{"target": RECIPIENT, "value": 0, "data": "0x"}],
        },
    }
    assert signer.sign_typed_data(typed_data) == "signature"
    assert len(api.digest) == 64
