import base64
import json
import os

import httpx
import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

from phase2.turnkey_signer import (
    EIP712_DOMAIN,
    NEG_RISK_EXCHANGE_V2,
    ORDER_FIELDS,
    TurnkeyApiClient,
    TurnkeyDepositWalletSigner,
    TurnkeySafeSigner,
    TurnkeySignerConfig,
    TurnkeyOrderBuilder,
    assert_safe_binding,
    build_clob_auth_typed_data,
    build_deposit_wallet_typed_data,
)


OWNER = "0x3be178DDd832A2e3C07De7C5d3bCB4B9b3a2E6F0"
WALLET = "0x76ed1371E6F80948D78e73ad0F9C9C56344809a7"
SAFE = "0x2c4c6e97b9ca306cc9827d4596b43c3c4905d057"


def config(tmp_path, private_value="1", owner=OWNER, *, wallet=WALLET,
           wallet_kind="deposit"):
    public_path = tmp_path / "api.public"
    private_path = tmp_path / "api.private"
    key = ec.derive_private_key(int(private_value, 16), ec.SECP256R1())
    public = key.public_key().public_numbers()
    prefix = "02" if public.y % 2 == 0 else "03"
    public_path.write_text(prefix + f"{public.x:064x}")
    private_path.write_text(private_value.zfill(64))
    # The production signer refuses group/world-readable key material.  Make
    # the temporary fixture obey the same rule on Linux CI (Windows ignores it).
    if os.name != "nt":
        private_path.chmod(0o600)
    return TurnkeySignerConfig(
        "org", "user", str(public_path), str(private_path), "private-key-id",
        owner, wallet, wallet_kind=wallet_kind,
    )


def order(amount=9_800_000):
    return {
        "primaryType": "Order",
        "types": {},
        "domain": {
            "name": "Polymarket CTF Exchange", "version": "2", "chainId": 137,
            "verifyingContract": NEG_RISK_EXCHANGE_V2,
        },
        "message": {
            "salt": 1, "maker": WALLET, "signer": WALLET, "tokenId": 2,
            "makerAmount": amount, "takerAmount": 20_000_000, "side": 0,
            "signatureType": 3, "timestamp": 123,
            "metadata": "0x" + "00" * 32, "builder": "0x" + "00" * 32,
        },
    }


def safe_order(amount=9_800_000):
    value = order(amount)
    value["types"] = {
        "EIP712Domain": list(EIP712_DOMAIN), "Order": list(ORDER_FIELDS)}
    value["message"].update(
        maker=SAFE, signer=OWNER, signatureType=2,
        tokenId=2 ** 255 + 123,
    )
    return value


def test_api_stamp_and_eip712_request(tmp_path):
    captured = {}

    def handler(request):
        captured["body"] = request.content.decode()
        captured["stamp"] = request.headers["X-Stamp"]
        return httpx.Response(200, json={"activity": {"result": {
            "signRawPayloadResult": {"r": "01", "s": "02", "v": "0"}
        }}})

    cfg = config(tmp_path)
    api = TurnkeyApiClient(cfg, transport=httpx.MockTransport(handler))
    try:
        signature = api.sign_eip712(build_deposit_wallet_typed_data(
            order(), deposit_wallet=WALLET))
    finally:
        api.close()
    assert signature == "0x" + "0" * 63 + "1" + "0" * 63 + "2" + "1b"
    body = json.loads(captured["body"])
    assert body["parameters"]["encoding"] == "PAYLOAD_ENCODING_EIP712"
    assert body["parameters"]["hashFunction"] == "HASH_FUNCTION_NOT_APPLICABLE"
    assert json.loads(body["parameters"]["payload"])["primaryType"] == "TypedDataSign"

    padded = captured["stamp"] + "=" * (-len(captured["stamp"]) % 4)
    stamp = json.loads(base64.urlsafe_b64decode(padded))
    assert stamp["scheme"] == "SIGNATURE_SCHEME_TK_API_P256"
    cfg_key = ec.derive_private_key(1, ec.SECP256R1()).public_key()
    cfg_key.verify(bytes.fromhex(stamp["signature"]), captured["body"].encode(),
                   ec.ECDSA(hashes.SHA256()))


def test_turnkey_zero_padded_recovery_parity_is_accepted(tmp_path):
    def handler(_request):
        return httpx.Response(200, json={"activity": {"result": {
            "signRawPayloadResult": {"r": "01", "s": "02", "v": "01"}
        }}})

    api = TurnkeyApiClient(config(tmp_path), transport=httpx.MockTransport(handler))
    try:
        signature = api.sign_eip712(build_deposit_wallet_typed_data(
            order(), deposit_wallet=WALLET))
    finally:
        api.close()
    assert signature.endswith("1c")


def test_api_can_sign_one_exact_policy_scoped_digest(tmp_path):
    captured = {}

    def handler(request):
        captured["body"] = json.loads(request.content)
        return httpx.Response(200, json={"activity": {"result": {
            "signRawPayloadResult": {"r": "01", "s": "02", "v": "0"}
        }}})

    api = TurnkeyApiClient(
        config(tmp_path), transport=httpx.MockTransport(handler))
    try:
        api.sign_digest("0x" + "ab" * 32)
    finally:
        api.close()
    params = captured["body"]["parameters"]
    assert params["payload"] == "ab" * 32
    assert params["encoding"] == "PAYLOAD_ENCODING_HEXADECIMAL"
    assert params["hashFunction"] == "HASH_FUNCTION_NO_OP"


@pytest.mark.parametrize("digest", ["", "0x01", "0x" + "zz" * 32])
def test_api_rejects_invalid_digest_before_turnkey(tmp_path, digest):
    api = TurnkeyApiClient(config(tmp_path), transport=httpx.MockTransport(
        lambda _request: pytest.fail("invalid digest reached Turnkey")))
    try:
        with pytest.raises(ValueError, match="digest"):
            api.sign_digest(digest)
    finally:
        api.close()


def test_tkcli_p256_suffix_is_accepted_without_leaking_key(tmp_path):
    cfg = config(tmp_path)
    private_path = tmp_path / "api.private"
    private_path.write_text(private_path.read_text() + ":p256")
    api = TurnkeyApiClient(cfg, transport=httpx.MockTransport(
        lambda _request: httpx.Response(500)))
    api.close()


class FakeApi:
    def __init__(self):
        self.payload = None

    def sign_eip712(self, payload):
        self.payload = payload
        return "0x" + "11" * 64 + "1b"


def test_deposit_wallet_signature_has_policy_visible_payload_and_trailer(tmp_path):
    api = FakeApi()
    signature = TurnkeyDepositWalletSigner(config(tmp_path), api).sign_order(order())
    assert api.payload["message"]["contents"]["maker"] == WALLET
    assert api.payload["message"]["verifyingContract"] == WALLET
    assert api.payload["types"]["TypedDataSign"][0] == {
        "name": "contents", "type": "Order"}
    assert api.payload["message"]["contents"]["tokenId"] == "2"
    assert signature.startswith("0x" + "11" * 64 + "1b")
    assert signature.endswith(len(
        "Order(uint256 salt,address maker,address signer,uint256 tokenId,"
        "uint256 makerAmount,uint256 takerAmount,uint8 side,uint8 signatureType,"
        "uint256 timestamp,bytes32 metadata,bytes32 builder)"
    ).to_bytes(2, "big").hex())


def test_safe_signature_is_plain_policy_visible_eip712(tmp_path):
    api = FakeApi()
    cfg = config(tmp_path, wallet=SAFE, wallet_kind="safe")
    signature = TurnkeySafeSigner(cfg, api).sign_order(safe_order())
    assert signature == "0x" + "11" * 64 + "1b"
    assert api.payload["primaryType"] == "Order"
    assert api.payload["message"]["maker"] == SAFE.lower()
    assert api.payload["message"]["signer"] == OWNER.lower()
    assert api.payload["domain"]["verifyingContract"] == (
        NEG_RISK_EXCHANGE_V2.lower())
    assert api.payload["message"]["signatureType"] == 2
    assert api.payload["message"]["tokenId"] == str(2 ** 255 + 123)


def test_safe_remote_signature_matches_standard_eip712(tmp_path):
    from eth_account import Account
    from eth_account.messages import encode_typed_data

    owner_key = "0x" + "0" * 63 + "2"
    owner = Account.from_key(owner_key).address
    value = safe_order()
    value["message"]["signer"] = owner

    class LocalEip712Api:
        def sign_eip712(self, payload):
            signed = Account.sign_message(
                encode_typed_data(full_message=payload), private_key=owner_key)
            return "0x" + signed.signature.hex()

    expected = Account.sign_message(
        encode_typed_data(full_message=value), private_key=owner_key)
    actual = TurnkeySafeSigner(
        config(tmp_path, owner=owner, wallet=SAFE, wallet_kind="safe"),
        LocalEip712Api()).sign_order(value)
    assert actual == "0x" + expected.signature.hex()


def test_clob_auth_is_policy_visible_and_matches_sdk_signature(tmp_path):
    import time

    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from py_clob_client_v2.headers.headers import sign_clob_auth_message
    from py_clob_client_v2.signer import Signer

    owner_key = "0x" + "0" * 63 + "2"
    owner = Account.from_key(owner_key).address
    timestamp = int(time.time())
    payload = build_clob_auth_typed_data(
        address=owner, timestamp=timestamp, nonce=0)
    assert payload["primaryType"] == "ClobAuth"
    assert payload["domain"] == {
        "name": "ClobAuthDomain", "version": "1", "chainId": 137}
    assert payload["message"]["address"] == owner.lower()
    assert payload["message"]["nonce"] == 0

    expected = sign_clob_auth_message(Signer(owner_key, 137), timestamp, 0)
    actual = Account.sign_message(
        encode_typed_data(full_message=payload), private_key=owner_key)
    assert "0x" + actual.signature.hex() == expected


def test_safe_clob_auth_uses_turnkey_typed_payload(tmp_path):
    import time

    api = FakeApi()
    cfg = config(tmp_path, wallet=SAFE, wallet_kind="safe")
    signature = TurnkeySafeSigner(cfg, api).sign_clob_auth(
        timestamp=int(time.time()), nonce=0)
    assert signature == "0x" + "11" * 64 + "1b"
    assert api.payload["primaryType"] == "ClobAuth"
    assert api.payload["message"]["address"] == OWNER.lower()


def test_clob_auth_rejects_nonzero_nonce_and_stale_time():
    import time

    with pytest.raises(ValueError, match="nonce 0"):
        build_clob_auth_typed_data(
            address=OWNER, timestamp=int(time.time()), nonce=1)
    with pytest.raises(ValueError, match="five-minute"):
        build_clob_auth_typed_data(address=OWNER, timestamp=1, nonce=0)


@pytest.mark.parametrize("mutation", [
    lambda value: value["message"].update(maker=WALLET),
    lambda value: value["message"].update(signer=SAFE),
    lambda value: value["message"].update(signatureType=3),
    lambda value: value["message"].update(takerAmount=25_000_001),
])
def test_safe_policy_mismatch_fails_before_turnkey(tmp_path, mutation):
    value = safe_order()
    mutation(value)
    api = FakeApi()
    cfg = config(tmp_path, wallet=SAFE, wallet_kind="safe")
    with pytest.raises(RuntimeError, match="outside the Turnkey LP policy"):
        TurnkeySafeSigner(cfg, api).sign_order(value)
    assert api.payload is None


@pytest.mark.parametrize("mutation", [
    lambda value: value["message"].update(maker=OWNER),
    lambda value: value["message"].update(signatureType=0),
    lambda value: value["message"].update(makerAmount=25_000_001),
    lambda value: value["domain"].update(chainId=1),
    lambda value: value["domain"].update(verifyingContract=OWNER),
])
def test_policy_mismatch_fails_before_turnkey(tmp_path, mutation):
    value = order()
    mutation(value)
    api = FakeApi()
    with pytest.raises(RuntimeError, match="outside the Turnkey LP policy"):
        TurnkeyDepositWalletSigner(config(tmp_path), api).sign_order(value)
    assert api.payload is None


def test_clob_builder_uses_remote_signer_and_rejects_market_orders(tmp_path):
    from py_clob_client_v2.clob_types import OrderArgsV2, PartialCreateOrderOptions
    from py_clob_client_v2.order_builder.constants import BUY

    api = FakeApi()
    signer = TurnkeyDepositWalletSigner(config(tmp_path), api)
    builder = TurnkeyOrderBuilder(signer, funder=WALLET)
    signed = builder.build_order(
        OrderArgsV2(token_id="2", price=0.49, size=20, side=BUY),
        PartialCreateOrderOptions(tick_size="0.01", neg_risk=True),
    )
    assert signed.maker.lower() == WALLET.lower()
    assert signed.signer.lower() == WALLET.lower()
    assert int(signed.signatureType) == 3
    assert signed.signature.startswith("0x" + "11" * 64 + "1b")
    with pytest.raises(RuntimeError, match="does not allow market orders"):
        builder.build_market_order(None, None)


def test_safe_builder_uses_safe_funder_and_eoa_signer(tmp_path):
    from py_clob_client_v2.clob_types import OrderArgsV2, PartialCreateOrderOptions
    from py_clob_client_v2.order_builder.constants import BUY

    cfg = config(tmp_path, wallet=SAFE, wallet_kind="safe")
    signer = TurnkeySafeSigner(cfg, FakeApi())
    builder = TurnkeyOrderBuilder(signer, funder=SAFE)
    signed = builder.build_order(
        OrderArgsV2(token_id="2", price=0.49, size=20, side=BUY),
        PartialCreateOrderOptions(tick_size="0.01", neg_risk=False),
    )
    assert signed.maker.lower() == SAFE.lower()
    assert signed.signer.lower() == OWNER.lower()
    assert int(signed.signatureType) == 2


def test_safe_binding_verifies_single_owner_and_threshold(tmp_path):
    from eth_abi import encode

    replies = iter([
        "0x" + encode(["address[]"], [[OWNER]]).hex(),
        "0x" + (1).to_bytes(32, "big").hex(),
    ])
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"result": next(replies)}))
    assert_safe_binding(
        config(tmp_path, wallet=SAFE, wallet_kind="safe"),
        transport=transport)


def test_safe_binding_rejects_wrong_owner(tmp_path):
    from eth_abi import encode

    replies = iter([
        "0x" + encode(["address[]"], [[WALLET]]).hex(),
        "0x" + (1).to_bytes(32, "big").hex(),
    ])
    transport = httpx.MockTransport(
        lambda _request: httpx.Response(200, json={"result": next(replies)}))
    with pytest.raises(RuntimeError, match="sole 1/1 Safe owner"):
        assert_safe_binding(
            config(tmp_path, wallet=SAFE, wallet_kind="safe"),
            transport=transport)


def test_remote_signer_rejects_raw_hashes(tmp_path):
    signer = TurnkeyDepositWalletSigner(config(tmp_path), FakeApi())
    with pytest.raises(RuntimeError, match="policy-visible EIP-712"):
        signer.sign(b"\x00" * 32)


def test_remote_signature_matches_official_local_poly1271_format(tmp_path):
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from py_clob_client_v2.signer import Signer
    from py_clob_client_v2.order_utils import ExchangeOrderBuilderV2

    owner_key = "0x" + "0" * 63 + "2"
    owner = Account.from_key(owner_key).address

    class LocalEip712Api:
        def sign_eip712(self, payload):
            signed = Account.sign_message(
                encode_typed_data(full_message=payload), private_key=owner_key)
            return "0x" + signed.signature.hex()

    value = order()
    official = ExchangeOrderBuilderV2(
        NEG_RISK_EXCHANGE_V2, 137, Signer(owner_key, 137))
    expected = official._build_poly_1271_order_signature(value)
    actual = TurnkeyDepositWalletSigner(
        config(tmp_path, owner=owner), LocalEip712Api()).sign_order(value)
    assert actual == expected
