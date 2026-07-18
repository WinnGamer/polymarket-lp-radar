import pytest

from phase2.bridge_withdraw import transfer_calldata


RECIPIENT = "0x" + "12" * 20


def test_transfer_calldata_is_exact_erc20_transfer():
    assert transfer_calldata(RECIPIENT, 26_000_000) == (
        "0xa9059cbb" + ("12" * 20).zfill(64) + f"{26_000_000:064x}")


@pytest.mark.parametrize("amount", [0, 26_000_001])
def test_transfer_calldata_rejects_amount_outside_test_wallet_cap(amount):
    with pytest.raises(ValueError, match="between 1 and 26"):
        transfer_calldata(RECIPIENT, amount)
