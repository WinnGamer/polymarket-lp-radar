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
