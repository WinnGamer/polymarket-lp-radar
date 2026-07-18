"""CLOB client boundary for an authorized hosted Deposit Wallet signer."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class SessionClobPreflight:
    signer_address: str
    wallet_address: str
    collateral_balance: float
    ready: bool


def build_session_clob_client(
        manager: Any, *, host: str, api_key: str, api_secret: str,
        api_passphrase: str, builder_code: str = "",
        client_factory: Callable[..., Any] | None = None) -> Any:
    """Build only after fresh on-chain readiness; maker/funder is the user wallet."""
    status = manager.status()
    if status.trade_ready is not True:
        raise RuntimeError(f"fail-closed: hosted signer is not ready: {status.reason}")
    private_key = manager.private_key_for_signing()
    if not api_key or not api_secret or not api_passphrase:
        raise RuntimeError("fail-closed: CLOB L2 credentials are missing")

    from py_clob_client_v2 import ApiCreds, BuilderConfig, ClobClient, SignatureTypeV2
    factory = client_factory or ClobClient
    builder = BuilderConfig(builder_code=builder_code) if builder_code else None
    client = factory(
        host=host, chain_id=137, key=private_key,
        creds=ApiCreds(api_key, api_secret, api_passphrase),
        signature_type=SignatureTypeV2.POLY_1271,
        funder=status.wallet_address, builder_config=builder,
        use_server_time=True, retry_on_error=False,
    )
    signer_address = client.builder.signer.address()
    if signer_address.lower() != status.signer_address.lower():
        raise RuntimeError("fail-closed: CLOB session signer mismatch")
    if str(client.builder.funder).lower() != status.wallet_address.lower():
        raise RuntimeError("fail-closed: CLOB Deposit Wallet mismatch")
    return client


def clob_preflight(client: Any, *, expected_signer: str,
                   expected_wallet: str) -> SessionClobPreflight:
    """Authenticated read only; never creates, posts, or cancels an order."""
    from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams
    signer = str(client.builder.signer.address())
    wallet = str(client.builder.funder)
    if signer.lower() != expected_signer.lower():
        raise RuntimeError("fail-closed: preflight signer mismatch")
    if wallet.lower() != expected_wallet.lower():
        raise RuntimeError("fail-closed: preflight wallet mismatch")
    response = client.get_balance_allowance(BalanceAllowanceParams(
        asset_type=AssetType.COLLATERAL, signature_type=3))
    if not isinstance(response, dict) or "balance" not in response:
        raise RuntimeError("fail-closed: malformed CLOB collateral response")
    try:
        raw_balance = int(response["balance"])
    except (TypeError, ValueError) as exc:
        raise RuntimeError("fail-closed: malformed CLOB collateral balance") from exc
    return SessionClobPreflight(
        signer, wallet, raw_balance / 1_000_000, True)
