"""Authenticated Phase 2 checks that cannot create, cancel, or sign orders."""
from __future__ import annotations

from .owner_spike import OwnerSpikeConfig, _client, build_parser


def main() -> int:
    from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams

    config = OwnerSpikeConfig.from_env(build_parser().parse_args(["auth"]))
    config.validate()
    client = _client(config)
    collateral = client.get_balance_allowance(BalanceAllowanceParams(
        asset_type=AssetType.COLLATERAL,
        signature_type=config.signature_type,
    ))
    if not isinstance(collateral, dict) or "balance" not in collateral:
        raise RuntimeError("fail-closed: malformed collateral response")
    orders = client.get_open_orders()
    if not isinstance(orders, list):
        raise RuntimeError("fail-closed: malformed open-orders response")
    print(f"wallet_kind={config.wallet_kind}")
    print(f"signature_type={config.signature_type}")
    print(f"signer={client.signer.address()}")
    print(f"funder={config.deposit_wallet}")
    print(f"collateral_raw={collateral['balance']}")
    print(f"open_orders={len(orders)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
