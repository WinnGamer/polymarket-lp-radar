"""One-shot Turnkey withdrawal from a POLY_1271 deposit wallet."""
from __future__ import annotations

import argparse
import os
import time

from eth_account.messages import (
    _hash_eip191_message,
    encode_defunct,
    encode_typed_data,
)

from .turnkey_signer import TurnkeyApiClient, TurnkeySignerConfig


CONFIRMATION = "I_CONFIRM_EXACT_PUSD_WITHDRAWAL"


def _address(value: str, name: str) -> str:
    if len(value) != 42 or not value.startswith("0x"):
        raise ValueError(f"invalid {name}")
    bytes.fromhex(value[2:])
    return value


def transfer_calldata(recipient: str, amount_raw: int) -> str:
    recipient = _address(recipient, "bridge address")
    if not 1 <= amount_raw <= 26_000_000:
        raise ValueError("withdraw amount must be between 1 and 26 pUSD")
    return "0xa9059cbb" + recipient[2:].lower().zfill(64) + f"{amount_raw:064x}"


class _PreparedDigest(RuntimeError):
    def __init__(self, digest: str):
        super().__init__(digest)
        self.digest = digest


class ExactTurnkeyRelayerSigner:
    def __init__(self, address: str, *, expected_digest: str = "",
                 api: TurnkeyApiClient | None = None,
                 allow_relayer_nonce: bool = False):
        self._address = _address(address, "owner address")
        self.expected_digest = expected_digest.lower().removeprefix("0x")
        self.api = api
        self.allow_relayer_nonce = allow_relayer_nonce

    def address(self) -> str:
        return self._address

    def sign_eip712_struct_hash(self, struct_hash: str) -> str:
        digest = _hash_eip191_message(
            encode_defunct(hexstr=struct_hash)).hex()
        if self.api is None:
            raise _PreparedDigest(digest)
        if not self.allow_relayer_nonce and digest.lower() != self.expected_digest:
            raise RuntimeError("fail-closed: relayer digest changed after approval")
        return self.api.sign_digest(digest)

    def sign_typed_data(self, typed_data: dict) -> str:
        """Sign a DepositWallet Batch EIP-712 payload through Turnkey."""
        digest = _hash_eip191_message(
            encode_typed_data(full_message=typed_data)).hex()
        if self.api is None:
            raise _PreparedDigest(digest)
        return self.api.sign_digest(digest)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("prepare", "execute"), required=True)
    parser.add_argument("--bridge-address", required=True)
    parser.add_argument("--amount-raw", type=int, default=26_000_000)
    return parser


def main() -> int:
    from py_builder_relayer_client.client import RelayClient, RelayerTxType
    from py_builder_relayer_client.models import (
        DepositWalletCall,
        TransactionType,
    )
    from py_builder_signing_sdk.config import BuilderConfig
    from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds

    args = _parser().parse_args()
    if os.getenv("PHASE2_WITHDRAW_CONFIRMATION", "") != CONFIRMATION:
        raise ValueError("exact withdrawal confirmation is missing")
    config = TurnkeySignerConfig.from_env()
    config.validate()
    if config.wallet_kind != "deposit":
        raise ValueError("bridge withdrawal tool requires a POLY_1271 wallet")
    builder_values = (
        os.getenv("PHASE2_BUILDER_API_KEY", ""),
        os.getenv("PHASE2_BUILDER_SECRET", ""),
        os.getenv("PHASE2_BUILDER_PASSPHRASE", ""),
    )
    if not all(builder_values):
        raise ValueError("builder credentials are incomplete")
    builder = BuilderConfig(local_builder_creds=BuilderApiKeyCreds(
        key=builder_values[0], secret=builder_values[1],
        passphrase=builder_values[2]))
    expected = os.getenv("PHASE2_WITHDRAW_EXPECTED_DIGEST", "")
    api = TurnkeyApiClient(config) if args.mode == "execute" else None
    expected_bridge = os.getenv(
        "PHASE2_WITHDRAW_EXPECTED_BRIDGE_ADDRESS", "")
    if args.mode == "execute":
        if _address(expected_bridge, "expected bridge address").lower() != (
                args.bridge_address.lower()):
            raise RuntimeError("fail-closed: withdrawal bridge address changed")
        if args.amount_raw != 26_000_000:
            raise RuntimeError("fail-closed: withdrawal must be exactly 26 pUSD")
    signer = ExactTurnkeyRelayerSigner(
        config.owner_eoa, expected_digest=expected, api=api,
        allow_relayer_nonce=args.mode == "execute")
    relayer = RelayClient(
        os.getenv("PHASE2_RELAYER_URL", "https://relayer-v2.polymarket.com"),
        137, builder_config=builder, relay_tx_type=RelayerTxType.PROXY,
        rpc_url=os.getenv("PHASE2_RPC_URL", "https://polygon.drpc.org"))
    relayer.signer = signer
    wallet = _address(config.deposit_wallet, "deposit wallet")
    derived = relayer.get_expected_deposit_wallet()
    if derived.lower() != wallet.lower():
        raise RuntimeError(
            "fail-closed: configured deposit wallet does not match owner")
    nonce = str(relayer.get_nonce(
        signer.address(), TransactionType.WALLET.value)["nonce"])
    call = DepositWalletCall(
        target=os.getenv("PHASE2_PUSD_ADDRESS",
                         "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"),
        data=transfer_calldata(args.bridge_address, args.amount_raw), value="0")
    try:
        response = relayer.execute_deposit_wallet_batch(
            calls=[call], wallet_address=wallet, nonce=nonce,
            deadline=str(int(time.time()) + 600))
    except _PreparedDigest as prepared:
        print(f"withdraw_digest={prepared.digest}")
        return 0
    finally:
        if api is not None:
            api.close()
    print(f"transaction_id={response.transaction_id}")
    print(f"transaction_hash={response.transaction_hash or ''}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
