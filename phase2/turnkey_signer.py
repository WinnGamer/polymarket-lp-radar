"""Fail-closed Turnkey signer for Polymarket V2 smart-wallet orders.

The Turnkey API credential authorizes requests to Turnkey; it is not the
Polymarket owner key.  The owner key remains inside Turnkey and the service
submits the complete EIP-712 payload so Turnkey policies can inspect it.
"""
from __future__ import annotations

import base64
import json
import os
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec


CHAIN_ID = 137
WALLET_KIND_DEPOSIT = "deposit"
WALLET_KIND_SAFE = "safe"
STANDARD_EXCHANGE_V2 = "0xE111180000d2663C0091e4f400237545B87B996B"
NEG_RISK_EXCHANGE_V2 = "0xe2222d279d744050d28e00520010520000310F59"
ALLOWED_EXCHANGES = {STANDARD_EXCHANGE_V2.lower(), NEG_RISK_EXCHANGE_V2.lower()}
ZERO_BYTES32 = "0x" + "00" * 32

EIP712_DOMAIN = (
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
)
ORDER_FIELDS = (
    {"name": "salt", "type": "uint256"},
    {"name": "maker", "type": "address"},
    {"name": "signer", "type": "address"},
    {"name": "tokenId", "type": "uint256"},
    {"name": "makerAmount", "type": "uint256"},
    {"name": "takerAmount", "type": "uint256"},
    {"name": "side", "type": "uint8"},
    {"name": "signatureType", "type": "uint8"},
    {"name": "timestamp", "type": "uint256"},
    {"name": "metadata", "type": "bytes32"},
    {"name": "builder", "type": "bytes32"},
)
CLOB_AUTH_DOMAIN = (
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
)
CLOB_AUTH_FIELDS = (
    {"name": "address", "type": "address"},
    {"name": "timestamp", "type": "string"},
    {"name": "nonce", "type": "uint256"},
    {"name": "message", "type": "string"},
)
CLOB_AUTH_MESSAGE = "This message attests that I control the given wallet"
TYPED_DATA_SIGN_FIELDS = (
    {"name": "contents", "type": "Order"},
    {"name": "name", "type": "string"},
    {"name": "version", "type": "string"},
    {"name": "chainId", "type": "uint256"},
    {"name": "verifyingContract", "type": "address"},
    {"name": "salt", "type": "bytes32"},
)


def _required_env(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise ValueError(f"missing {name}")
    return value


def _read_secret(path_value: str, *, private: bool) -> str:
    path = Path(path_value)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("Turnkey API key path must be an existing absolute file")
    if private and os.name != "nt":
        mode = stat.S_IMODE(path.stat().st_mode)
        if mode & 0o077:
            raise ValueError("Turnkey API private key file must not be group/world accessible")
    value = path.read_text(encoding="utf-8").strip()
    if private and value.endswith(":p256"):
        value = value[:-5]
    if not value:
        raise ValueError("Turnkey API key file is empty")
    return value


@dataclass(frozen=True)
class TurnkeySignerConfig:
    organization_id: str
    service_user_id: str
    api_public_key_path: str
    api_private_key_path: str
    private_key_id: str
    owner_eoa: str
    deposit_wallet: str
    max_order_raw: int = 25_000_000
    api_base_url: str = "https://api.turnkey.com"
    wallet_kind: str = WALLET_KIND_DEPOSIT

    @property
    def funder(self) -> str:
        """Smart-wallet address holding collateral (kept compatible with old env)."""
        return self.deposit_wallet

    @property
    def signature_type(self) -> int:
        return 3 if self.wallet_kind == WALLET_KIND_DEPOSIT else 2

    @classmethod
    def from_env(cls) -> "TurnkeySignerConfig":
        return cls(
            organization_id=_required_env("PHASE2_TURNKEY_ORGANIZATION_ID"),
            service_user_id=_required_env("PHASE2_TURNKEY_SERVICE_USER_ID"),
            api_public_key_path=_required_env("PHASE2_TURNKEY_API_PUBLIC_KEY_FILE"),
            api_private_key_path=_required_env("PHASE2_TURNKEY_API_PRIVATE_KEY_FILE"),
            private_key_id=_required_env("PHASE2_TURNKEY_PRIVATE_KEY_ID"),
            owner_eoa=_required_env("PHASE2_OWNER_EOA"),
            deposit_wallet=(os.getenv("PHASE2_FUNDER_ADDRESS", "").strip()
                            or _required_env("PHASE2_DEPOSIT_WALLET")),
            max_order_raw=int(os.getenv("PHASE2_TURNKEY_MAX_ORDER_RAW", "25000000")),
            api_base_url=os.getenv("PHASE2_TURNKEY_API_URL", "https://api.turnkey.com"),
            wallet_kind=os.getenv(
                "PHASE2_WALLET_KIND", WALLET_KIND_DEPOSIT).strip().lower(),
        )

    def validate(self) -> None:
        from eth_utils import is_address

        if not is_address(self.owner_eoa) or not is_address(self.deposit_wallet):
            raise ValueError("invalid Turnkey owner or funder address")
        if self.wallet_kind not in {WALLET_KIND_DEPOSIT, WALLET_KIND_SAFE}:
            raise ValueError("PHASE2_WALLET_KIND must be deposit or safe")
        if (self.wallet_kind == WALLET_KIND_SAFE
                and self.owner_eoa.lower() == self.funder.lower()):
            raise ValueError("Safe funder must differ from its owner EOA")
        if not self.organization_id or not self.service_user_id or not self.private_key_id:
            raise ValueError("incomplete Turnkey identity")
        if not 1 <= self.max_order_raw <= 25_000_000:
            raise ValueError("Turnkey order cap must be between 1 and 25 pUSD/shares")
        if self.api_base_url.rstrip("/") != "https://api.turnkey.com":
            raise ValueError("only the production Turnkey API is allowed")


class TurnkeyApiClient:
    """Small audited boundary for one Turnkey activity: EIP-712 signing."""

    def __init__(self, config: TurnkeySignerConfig, *, transport: Any | None = None):
        config.validate()
        self.config = config
        self.public_key = _read_secret(config.api_public_key_path, private=False)
        private_hex = _read_secret(config.api_private_key_path, private=True)
        try:
            scalar = int(private_hex.removeprefix("0x"), 16)
            self._api_key = ec.derive_private_key(scalar, ec.SECP256R1())
        except (ValueError, TypeError) as exc:
            raise ValueError("invalid Turnkey P-256 API private key") from exc
        self._http = httpx.Client(timeout=15, transport=transport)

    def close(self) -> None:
        self._http.close()

    def _stamp(self, body: str) -> str:
        signature = self._api_key.sign(body.encode(), ec.ECDSA(hashes.SHA256())).hex()
        stamp = json.dumps({
            "publicKey": self.public_key,
            "scheme": "SIGNATURE_SCHEME_TK_API_P256",
            "signature": signature,
        }, separators=(",", ":"))
        return base64.urlsafe_b64encode(stamp.encode()).decode().rstrip("=")

    @staticmethod
    def _find_sign_result(value: Any) -> dict[str, Any] | None:
        if isinstance(value, dict):
            result = value.get("signRawPayloadResult")
            if isinstance(result, dict):
                return result
            for child in value.values():
                found = TurnkeyApiClient._find_sign_result(child)
                if found is not None:
                    return found
        elif isinstance(value, list):
            for child in value:
                found = TurnkeyApiClient._find_sign_result(child)
                if found is not None:
                    return found
        return None

    def sign_eip712(self, payload: dict[str, Any]) -> str:
        return self._sign_raw(
            json.dumps(payload, separators=(",", ":")),
            encoding="PAYLOAD_ENCODING_EIP712",
            hash_function="HASH_FUNCTION_NOT_APPLICABLE",
        )

    def sign_digest(self, digest: str) -> str:
        """Sign one already-hashed 32-byte digest for a policy-scoped relayer."""
        raw = digest.removeprefix("0x")
        if len(raw) != 64:
            raise ValueError("Turnkey digest must be exactly 32 bytes")
        try:
            bytes.fromhex(raw)
        except ValueError as exc:
            raise ValueError("Turnkey digest must be hexadecimal") from exc
        return self._sign_raw(
            raw, encoding="PAYLOAD_ENCODING_HEXADECIMAL",
            hash_function="HASH_FUNCTION_NO_OP")

    def _sign_raw(self, payload: str, *, encoding: str,
                  hash_function: str) -> str:
        body = json.dumps({
            "type": "ACTIVITY_TYPE_SIGN_RAW_PAYLOAD_V2",
            "timestampMs": str(int(time.time() * 1000)),
            "organizationId": self.config.organization_id,
            "parameters": {
                "signWith": self.config.private_key_id,
                "payload": payload,
                "encoding": encoding,
                "hashFunction": hash_function,
            },
        }, separators=(",", ":"))
        response = self._http.post(
            self.config.api_base_url.rstrip("/") + "/public/v1/submit/sign_raw_payload",
            content=body,
            headers={"Content-Type": "application/json", "X-Stamp": self._stamp(body)},
        )
        response.raise_for_status()
        result = self._find_sign_result(response.json())
        if result is None:
            raise RuntimeError("fail-closed: Turnkey returned no signature")
        try:
            r = str(result["r"]).removeprefix("0x").zfill(64)
            s = str(result["s"]).removeprefix("0x").zfill(64)
            raw_parity = str(result["v"]).lower()
            if raw_parity in {"0", "00", "0x0", "0x00"}:
                parity = 0
            elif raw_parity in {"1", "01", "0x1", "0x01"}:
                parity = 1
            else:
                raise ValueError("unsupported recovery parity")
        except (KeyError, TypeError, ValueError) as exc:
            raise RuntimeError("fail-closed: malformed Turnkey signature") from exc
        if len(r) != 64 or len(s) != 64 or parity not in (0, 1):
            raise RuntimeError("fail-closed: malformed Turnkey signature")
        return "0x" + r + s + ("1b" if parity == 0 else "1c")


def build_deposit_wallet_typed_data(
        order_typed_data: dict[str, Any], *, deposit_wallet: str) -> dict[str, Any]:
    """Wrap a Polymarket Order using the ERC-7739 Deposit Wallet envelope."""
    domain = dict(order_typed_data.get("domain") or {})
    message = dict(order_typed_data.get("message") or {})
    # Turnkey rejects EIP-712 uint256 values that exceed JSON's safe integer
    # range when they are serialized as JSON numbers. Polymarket token IDs are
    # full-width uint256 values, so preserve them as decimal strings. This does
    # not change the value encoded into the EIP-712 digest.
    if "tokenId" in message:
        message["tokenId"] = str(message["tokenId"])
    for field in ("metadata", "builder"):
        value = message.get(field)
        if isinstance(value, bytes):
            message[field] = "0x" + value.hex()
    return {
        "primaryType": "TypedDataSign",
        "types": {
            "EIP712Domain": list(EIP712_DOMAIN),
            "Order": list(ORDER_FIELDS),
            "TypedDataSign": list(TYPED_DATA_SIGN_FIELDS),
        },
        "domain": domain,
        "message": {
            "contents": message,
            "name": "DepositWallet",
            "version": "1",
            "chainId": CHAIN_ID,
            "verifyingContract": deposit_wallet,
            "salt": ZERO_BYTES32,
        },
    }


def _turnkey_order_payload(order_typed_data: dict[str, Any]) -> dict[str, Any]:
    """Make a normal Order payload lossless and JSON-safe for Turnkey."""
    payload = {
        "primaryType": order_typed_data.get("primaryType"),
        "types": dict(order_typed_data.get("types") or {}),
        "domain": dict(order_typed_data.get("domain") or {}),
        "message": dict(order_typed_data.get("message") or {}),
    }
    if "tokenId" in payload["message"]:
        payload["message"]["tokenId"] = str(payload["message"]["tokenId"])
    for field in ("maker", "signer"):
        value = payload["message"].get(field)
        if isinstance(value, str):
            payload["message"][field] = value.lower()
    contract = payload["domain"].get("verifyingContract")
    if isinstance(contract, str):
        payload["domain"]["verifyingContract"] = contract.lower()
    for field in ("metadata", "builder"):
        value = payload["message"].get(field)
        if isinstance(value, bytes):
            payload["message"][field] = "0x" + value.hex()
    return payload


def build_clob_auth_typed_data(*, address: str, timestamp: int,
                               nonce: int = 0) -> dict[str, Any]:
    """Build the policy-visible EIP-712 payload used for L1 CLOB auth."""
    from eth_utils import is_address

    now = int(time.time())
    if not is_address(address):
        raise ValueError("invalid CLOB auth signer address")
    if nonce != 0:
        raise ValueError("CLOB credential bootstrap is locked to nonce 0")
    if abs(int(timestamp) - now) > 300:
        raise ValueError("CLOB server timestamp is outside the five-minute window")
    return {
        "primaryType": "ClobAuth",
        "types": {
            "EIP712Domain": list(CLOB_AUTH_DOMAIN),
            "ClobAuth": list(CLOB_AUTH_FIELDS),
        },
        "domain": {
            "name": "ClobAuthDomain",
            "version": "1",
            "chainId": CHAIN_ID,
        },
        "message": {
            # Address casing is not part of EIP-712 encoding. Canonicalize it
            # so Turnkey's policy string comparison is deterministic.
            "address": address.lower(),
            "timestamp": str(int(timestamp)),
            "nonce": nonce,
            "message": CLOB_AUTH_MESSAGE,
        },
    }


def _valid_order(typed_data: dict[str, Any], *, maker: str, signer: str,
                 signature_type: int, max_order_raw: int) -> bool:
    domain = typed_data.get("domain") or {}
    message = typed_data.get("message") or {}
    try:
        return (
            typed_data.get("primaryType") == "Order"
            and domain.get("name") == "Polymarket CTF Exchange"
            and str(domain.get("version")) == "2"
            and int(domain.get("chainId")) == CHAIN_ID
            and str(domain.get("verifyingContract", "")).lower()
            in ALLOWED_EXCHANGES
            and str(message.get("maker", "")).lower() == maker.lower()
            and str(message.get("signer", "")).lower() == signer.lower()
            and int(message.get("signatureType")) == signature_type
            and 0 <= int(message.get("makerAmount")) <= max_order_raw
            and 0 <= int(message.get("takerAmount")) <= max_order_raw
        )
    except (TypeError, ValueError):
        return False


def assert_safe_binding(config: TurnkeySignerConfig, *,
                        transport: Any | None = None) -> None:
    """Verify the configured funder is a 1/1 Safe owned by the signer EOA."""
    if config.wallet_kind != WALLET_KIND_SAFE:
        return
    from eth_abi import decode as abi_decode

    rpc_url = os.getenv(
        "PHASE2_RPC_URL", "https://polygon-bor-rpc.publicnode.com")
    with httpx.Client(timeout=15, transport=transport) as client:
        def call(data: str) -> str:
            response = client.post(rpc_url, json={
                "jsonrpc": "2.0", "id": 1, "method": "eth_call",
                "params": [{"to": config.funder, "data": data}, "latest"],
            })
            response.raise_for_status()
            body = response.json()
            if not isinstance(body, dict) or not isinstance(body.get("result"), str):
                raise RuntimeError("fail-closed: Safe RPC verification failed")
            return body["result"]

        try:
            owners = abi_decode(
                ["address[]"], bytes.fromhex(call("0xa0e67e2b")[2:]))[0]
            threshold = int(call("0xe75235b8"), 16)
        except Exception as exc:
            raise RuntimeError(
                "fail-closed: unable to verify Safe owner binding") from exc
    normalized = tuple(str(value).lower() for value in owners)
    if normalized != (config.owner_eoa.lower(),) or threshold != 1:
        raise RuntimeError("fail-closed: signer is not the sole 1/1 Safe owner")


class TurnkeyDepositWalletSigner:
    """Produces the ERC-7739 signature consumed by Polymarket's Deposit Wallet."""

    def __init__(self, config: TurnkeySignerConfig, api: TurnkeyApiClient):
        config.validate()
        self.config = config
        self.api = api

    def address(self) -> str:
        return self.config.owner_eoa

    def get_chain_id(self) -> int:
        return CHAIN_ID

    def sign(self, _message_hash: bytes) -> str:
        raise RuntimeError(
            "fail-closed: Turnkey signer accepts policy-visible EIP-712 orders only")

    def _validate_order(self, typed_data: dict[str, Any]) -> None:
        if not _valid_order(
                typed_data, maker=self.config.funder,
                signer=self.config.funder, signature_type=3,
                max_order_raw=self.config.max_order_raw):
            raise RuntimeError("fail-closed: order is outside the Turnkey LP policy")

    def sign_order(self, typed_data: dict[str, Any]) -> str:
        """Sign one validated V2 order and attach the ERC-7739 trailer."""
        from eth_abi import encode as abi_encode
        from eth_utils import keccak

        self._validate_order(typed_data)
        payload = build_deposit_wallet_typed_data(
            typed_data, deposit_wallet=self.config.deposit_wallet)
        inner = self.api.sign_eip712(payload).removeprefix("0x")
        message = typed_data["message"]
        order_type = (
            "Order(uint256 salt,address maker,address signer,uint256 tokenId,"
            "uint256 makerAmount,uint256 takerAmount,uint8 side,uint8 signatureType,"
            "uint256 timestamp,bytes32 metadata,bytes32 builder)"
        )
        domain_type = (
            "EIP712Domain(string name,string version,uint256 chainId,address verifyingContract)"
        )
        def bytes32(value: Any) -> bytes:
            if isinstance(value, bytes):
                raw = value
            else:
                raw = bytes.fromhex(str(value).removeprefix("0x"))
            if len(raw) != 32:
                raise RuntimeError("fail-closed: malformed order bytes32 field")
            return raw

        contents_hash = keccak(abi_encode(
            ["bytes32", "uint256", "address", "address", "uint256", "uint256",
             "uint256", "uint8", "uint8", "uint256", "bytes32", "bytes32"],
            [keccak(text=order_type), int(message["salt"]), message["maker"],
             message["signer"], int(message["tokenId"]), int(message["makerAmount"]),
             int(message["takerAmount"]), int(message["side"]),
             int(message["signatureType"]), int(message["timestamp"]),
             bytes32(message["metadata"]), bytes32(message["builder"])],
        ))
        domain = typed_data["domain"]
        domain_separator = keccak(abi_encode(
            ["bytes32", "bytes32", "bytes32", "uint256", "address"],
            [keccak(text=domain_type), keccak(text=domain["name"]),
             keccak(text=str(domain["version"])), int(domain["chainId"]),
             domain["verifyingContract"]],
        ))
        encoded_type = order_type.encode().hex()
        return ("0x" + inner + domain_separator.hex() + contents_hash.hex()
                + encoded_type + len(order_type).to_bytes(2, "big").hex())


class TurnkeySafeSigner:
    """Sign policy-visible CLOB orders for an existing owner-controlled Safe."""

    def __init__(self, config: TurnkeySignerConfig, api: TurnkeyApiClient):
        config.validate()
        if config.wallet_kind != WALLET_KIND_SAFE:
            raise ValueError("TurnkeySafeSigner requires wallet_kind=safe")
        self.config = config
        self.api = api

    def address(self) -> str:
        return self.config.owner_eoa

    def get_chain_id(self) -> int:
        return CHAIN_ID

    def sign(self, _message_hash: bytes) -> str:
        raise RuntimeError(
            "fail-closed: Turnkey signer accepts policy-visible EIP-712 orders only")

    def sign_order(self, typed_data: dict[str, Any]) -> str:
        if not _valid_order(
                typed_data, maker=self.config.funder,
                signer=self.config.owner_eoa, signature_type=2,
                max_order_raw=self.config.max_order_raw):
            raise RuntimeError("fail-closed: order is outside the Turnkey LP policy")
        return self.api.sign_eip712(_turnkey_order_payload(typed_data))

    def sign_clob_auth(self, *, timestamp: int, nonce: int = 0) -> str:
        """Sign one narrowly validated L1 auth payload for L2 credentials."""
        payload = build_clob_auth_typed_data(
            address=self.config.owner_eoa, timestamp=timestamp, nonce=nonce)
        return self.api.sign_eip712(payload)


class TurnkeyOrderBuilder:
    """py-clob-client-v2 OrderBuilder replacement with remote V2 signing."""

    def __init__(self, signer: Any, *, funder: str,
                 signature_type: int | None = None):
        from py_clob_client_v2.order_builder.builder import OrderBuilder
        from py_clob_client_v2.order_utils import SignatureTypeV2

        resolved = (signature_type if signature_type is not None
                    else signer.config.signature_type)
        self._base = OrderBuilder(
            signer=signer, signature_type=SignatureTypeV2(resolved), funder=funder)
        self.signer = signer
        self.signature_type = SignatureTypeV2(resolved)
        self.funder = funder

    def __getattr__(self, name: str) -> Any:
        return getattr(self._base, name)

    def build_order(self, order_args: Any, options: Any, version: int = 2,
                    fee_rate_bps: int | None = None) -> Any:
        del fee_rate_bps
        if version != 2:
            raise RuntimeError("fail-closed: Turnkey supports Polymarket V2 orders only")
        import dataclasses
        import time as _time

        from py_clob_client_v2.config import get_contract_config
        from py_clob_client_v2.constants import BYTES32_ZERO
        from py_clob_client_v2.order_builder.builder import ROUNDING_CONFIG
        from py_clob_client_v2.order_utils import ExchangeOrderBuilderV2, SignatureTypeV2
        from py_clob_client_v2.order_utils.model.order_data_v2 import OrderDataV2
        from py_clob_client_v2.order_utils.model.order_data_v2 import SignedOrderV2

        round_config = ROUNDING_CONFIG[options.tick_size]
        side, maker_amount, taker_amount = self._base.get_order_amounts(
            order_args.side, order_args.size, order_args.price, round_config)
        contracts = get_contract_config(CHAIN_ID)
        exchange = (contracts.neg_risk_exchange_v2
                    if options.neg_risk else contracts.exchange_v2)
        order_data = OrderDataV2(
            maker=self.funder,
            tokenId=order_args.token_id,
            makerAmount=str(maker_amount),
            takerAmount=str(taker_amount),
            side=side,
            signer=(self.funder if self.signature_type == SignatureTypeV2.POLY_1271
                    else self.signer.address()),
            signatureType=self.signature_type,
            timestamp=str(_time.time_ns() // 1_000_000),
            metadata=getattr(order_args, "metadata", BYTES32_ZERO),
            builder=order_args.builder_code,
            expiration=str(getattr(order_args, "expiration", 0)),
        )
        exchange_builder = ExchangeOrderBuilderV2(exchange, CHAIN_ID, self.signer)
        unsigned = exchange_builder.build_order(order_data)
        typed_data = exchange_builder.build_order_typed_data(unsigned)
        signature = self.signer.sign_order(typed_data)
        return SignedOrderV2(**{**dataclasses.asdict(unsigned), "signature": signature})

    def build_market_order(self, *_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("fail-closed: Turnkey LP signer does not allow market orders")


def build_turnkey_clob_client(
        config: TurnkeySignerConfig, *, api_key: str, api_secret: str,
        api_passphrase: str, builder_code: str = "",
        host: str = "https://clob.polymarket.com",
        api: TurnkeyApiClient | None = None) -> Any:
    """Build an L2 CLOB client without exposing a local Ethereum private key."""
    if not api_key or not api_secret or not api_passphrase:
        raise ValueError("Turnkey CLOB client requires all L2 credentials")
    from py_clob_client_v2 import ApiCreds, BuilderConfig, ClobClient, SignatureTypeV2

    assert_safe_binding(config)
    remote_api = api or TurnkeyApiClient(config)
    remote_signer = (TurnkeyDepositWalletSigner(config, remote_api)
                     if config.wallet_kind == WALLET_KIND_DEPOSIT
                     else TurnkeySafeSigner(config, remote_api))
    # The constructor currently requires a key to enter L2 mode. Replace both
    # local signer references before returning; this known scalar is never used.
    bootstrap_key = "0x" + "0" * 63 + "1"
    builder = BuilderConfig(builder_code=builder_code) if builder_code else None
    client = ClobClient(
        host=host, chain_id=CHAIN_ID, key=bootstrap_key,
        creds=ApiCreds(api_key, api_secret, api_passphrase),
        signature_type=SignatureTypeV2(config.signature_type),
        funder=config.funder, builder_config=builder,
        use_server_time=True, retry_on_error=False,
    )
    client.signer = remote_signer
    client.builder = TurnkeyOrderBuilder(
        remote_signer, funder=config.funder,
        signature_type=config.signature_type)
    return client
