"""Owner-only CLOB signer/auth spike with fail-closed live-trading guards."""
from __future__ import annotations

import argparse
import os
import re
import stat
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path


LIVE_CONFIRMATION = "I_ACCEPT_REAL_MONEY_RISK"
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
DEFAULT_HARD_CAP_USD = 20.0
DEFAULT_HARD_MAX_SHARES = 20.0
_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
_PRIVATE_KEY = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")
_BYTES32 = re.compile(r"^0x[0-9a-fA-F]{64}$")


def _local_owner_key_from_env() -> str:
    """Load a local owner key from one source without logging its value.

    The file form keeps a high-value key out of Docker inspect output and
    ordinary environment dumps.  It remains a custodial local signer: root on
    the host can still read it, so it is intentionally opt-in.
    """
    inline = os.getenv("PHASE2_OWNER_PRIVATE_KEY", "").strip()
    path_value = os.getenv("PHASE2_OWNER_PRIVATE_KEY_FILE", "").strip()
    if inline and path_value:
        raise ValueError(
            "set exactly one of PHASE2_OWNER_PRIVATE_KEY or "
            "PHASE2_OWNER_PRIVATE_KEY_FILE")
    if not path_value:
        return inline
    path = Path(path_value)
    if not path.is_absolute() or not path.is_file():
        raise ValueError("PHASE2_OWNER_PRIVATE_KEY_FILE must be an absolute regular file")
    if os.name != "nt" and stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise ValueError("PHASE2_OWNER_PRIVATE_KEY_FILE must have mode 600")
    return path.read_text(encoding="utf-8").strip()


@dataclass(frozen=True)
class OwnerSpikeConfig:
    mode: str
    host: str
    chain_id: int
    private_key: str
    api_key: str
    api_secret: str
    api_passphrase: str
    deposit_wallet: str
    builder_code: str
    token_id: str
    price: float
    size: float
    max_notional_usd: float
    confirmation: str
    neg_risk: bool = False
    signer_backend: str = "local"
    wallet_kind: str = "deposit"
    owner_eoa: str = ""

    @property
    def signature_type(self) -> int:
        return 3 if self.wallet_kind == "deposit" else 2

    @property
    def notional_usd(self) -> float:
        return self.price * self.size

    @classmethod
    def from_env(cls, args: argparse.Namespace) -> "OwnerSpikeConfig":
        return cls(
            mode=args.mode,
            host=os.getenv("PHASE2_CLOB_HOST", "https://clob.polymarket.com"),
            chain_id=int(os.getenv("PHASE2_CHAIN_ID", "137")),
            private_key=_local_owner_key_from_env(),
            api_key=os.getenv("PHASE2_CLOB_API_KEY", ""),
            api_secret=os.getenv("PHASE2_CLOB_SECRET", ""),
            api_passphrase=os.getenv("PHASE2_CLOB_PASSPHRASE", ""),
            deposit_wallet=os.getenv("PHASE2_DEPOSIT_WALLET", ""),
            builder_code=os.getenv("PHASE2_BUILDER_CODE", ""),
            token_id=args.token_id or os.getenv("PHASE2_TOKEN_ID", ""),
            price=args.price,
            size=args.size,
            max_notional_usd=float(os.getenv(
                "PHASE2_HARD_MAX_NOTIONAL_USD", str(DEFAULT_HARD_CAP_USD))),
            confirmation=os.getenv("PHASE2_LIVE_CONFIRMATION", ""),
            neg_risk=args.neg_risk or os.getenv("PHASE2_NEG_RISK", "").lower()
            in {"1", "true", "yes"},
            signer_backend=os.getenv("PHASE2_SIGNER_BACKEND", "local").lower(),
            wallet_kind=os.getenv("PHASE2_WALLET_KIND", "deposit").lower(),
            owner_eoa=os.getenv("PHASE2_OWNER_EOA", "").strip(),
        )

    def validate(self) -> None:
        if self.chain_id != 137:
            raise ValueError("owner spike is locked to Polygon mainnet (chain_id=137)")
        if self.mode not in {"inspect", "auth", "live"}:
            raise ValueError("mode must be inspect, auth, or live")
        if self.signer_backend not in {"local", "turnkey"}:
            raise ValueError("PHASE2_SIGNER_BACKEND must be local or turnkey")
        if self.wallet_kind not in {"deposit", "safe"}:
            raise ValueError("PHASE2_WALLET_KIND must be deposit or safe")
        if self.max_notional_usd <= 0 or self.max_notional_usd > DEFAULT_HARD_CAP_USD:
            raise ValueError(f"hard cap must be >0 and <= ${DEFAULT_HARD_CAP_USD:.2f}")
        if self.mode == "inspect":
            return

        required = [
            ("PHASE2_CLOB_API_KEY", self.api_key),
            ("PHASE2_CLOB_SECRET", self.api_secret),
            ("PHASE2_CLOB_PASSPHRASE", self.api_passphrase),
            ("PHASE2_DEPOSIT_WALLET", self.deposit_wallet),
        ]
        if self.signer_backend == "local":
            required.append(("PHASE2_OWNER_PRIVATE_KEY", self.private_key))
        missing = [name for name, value in required if not value]
        if missing:
            raise ValueError("missing secrets/config: " + ", ".join(missing))
        if (self.signer_backend == "local"
                and not _PRIVATE_KEY.fullmatch(self.private_key)):
            raise ValueError("PHASE2_OWNER_PRIVATE_KEY has an invalid format")
        if self.signer_backend == "local" and self.owner_eoa:
            if not _ADDRESS.fullmatch(self.owner_eoa):
                raise ValueError("PHASE2_OWNER_EOA must be a Polygon address")
            from eth_account import Account

            actual = Account.from_key(self.private_key).address
            if actual.lower() != self.owner_eoa.lower():
                raise ValueError(
                    "fail-closed: local owner key does not match PHASE2_OWNER_EOA")
        if not _ADDRESS.fullmatch(self.deposit_wallet):
            raise ValueError("PHASE2_DEPOSIT_WALLET/funder must be a Polygon address")
        if self.builder_code and not _BYTES32.fullmatch(self.builder_code):
            raise ValueError("PHASE2_BUILDER_CODE must be bytes32")
        if self.mode != "live":
            return

        if self.confirmation != LIVE_CONFIRMATION:
            raise ValueError("live mode is locked: set the exact confirmation phrase")
        if not self.token_id or not self.token_id.isdigit():
            raise ValueError("live mode requires a numeric outcome token id")
        if not 0 < self.price < 1 or self.size <= 0:
            raise ValueError("price must be in (0,1) and size must be positive")
        # Compare decimal user inputs as decimals. Binary float multiplication
        # can turn an exact boundary such as 0.68 * 20 into a value infinitesimally
        # above 13.60 and incorrectly trip the fail-closed cap.
        notional = Decimal(str(self.price)) * Decimal(str(self.size))
        hard_cap = Decimal(str(self.max_notional_usd))
        if notional > hard_cap:
            raise ValueError(
                f"order notional ${self.notional_usd:.4f} exceeds "
                f"hard cap ${self.max_notional_usd:.2f}")
        if self.size > DEFAULT_HARD_MAX_SHARES:
            raise ValueError(
                f"order size {self.size:g} exceeds hard cap "
                f"{DEFAULT_HARD_MAX_SHARES:g} shares")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("inspect", "auth", "live"), nargs="?",
                        default="inspect")
    parser.add_argument("--token-id", default="")
    parser.add_argument("--price", type=float, default=0.01)
    parser.add_argument("--size", type=float, default=5.0)
    parser.add_argument(
        "--neg-risk", action="store_true",
        help="explicitly authorize Neg Risk routing; live metadata must match",
    )
    return parser


def assert_market_routing(configured_neg_risk: bool, live_neg_risk: bool) -> None:
    """Refuse to sign against a different exchange than live metadata requires."""
    if bool(live_neg_risk) != bool(configured_neg_risk):
        raise RuntimeError(
            "fail-closed: configured neg_risk does not match live market metadata")


def assert_geoblock_allowed(payload: object) -> tuple[str, str]:
    """Refuse live trading unless Polymarket explicitly allows this IP."""
    if not isinstance(payload, dict) or payload.get("blocked") is not False:
        raise RuntimeError("fail-closed: Polymarket geoblock did not explicitly allow trading")
    country = str(payload.get("country") or "unknown")
    region = str(payload.get("region") or "unknown")
    return country, region


def cancel_order_by_id(client, order_id: str, payload_type=None):
    """Cancel one V2 order using the SDK's typed payload contract."""
    if payload_type is None:
        from py_clob_client_v2.clob_types import OrderPayload
        payload_type = OrderPayload
    return client.cancel_order(payload_type(orderID=order_id))


def cancel_spike_order(client, order_id: str, payload_type=None):
    """Cancel only the order created by this spike; never widen to the account."""
    try:
        return cancel_order_by_id(client, order_id, payload_type)
    except Exception as exc:
        raise RuntimeError(
            "CRITICAL: targeted spike-order cancellation failed; "
            "no account-wide cancellation was attempted") from exc


def _client(config: OwnerSpikeConfig):
    if config.signer_backend == "turnkey":
        from .turnkey_signer import TurnkeySignerConfig, build_turnkey_clob_client

        turnkey = TurnkeySignerConfig.from_env()
        turnkey.validate()
        if turnkey.deposit_wallet.lower() != config.deposit_wallet.lower():
            raise RuntimeError("fail-closed: Turnkey Deposit Wallet mismatch")
        if getattr(turnkey, "wallet_kind", "deposit") != config.wallet_kind:
            raise RuntimeError("fail-closed: Turnkey wallet kind mismatch")
        return build_turnkey_clob_client(
            turnkey, api_key=config.api_key, api_secret=config.api_secret,
            api_passphrase=config.api_passphrase,
            builder_code=config.builder_code, host=config.host,
        )

    from py_clob_client_v2 import ApiCreds, BuilderConfig, ClobClient, SignatureTypeV2

    builder = BuilderConfig(builder_code=config.builder_code) if config.builder_code else None
    return ClobClient(
        host=config.host,
        chain_id=config.chain_id,
        key=config.private_key,
        creds=ApiCreds(config.api_key, config.api_secret, config.api_passphrase),
        signature_type=SignatureTypeV2(config.signature_type),
        funder=config.deposit_wallet,
        builder_config=builder,
        use_server_time=True,
        retry_on_error=False,
    )


def run(config: OwnerSpikeConfig) -> int:
    config.validate()
    import httpx

    if config.mode == "inspect":
        response = httpx.get(f"{config.host}/time", timeout=10)
        response.raise_for_status()
        print("inspect: CLOB reachable; no secrets loaded; no authenticated call made")
        return 0

    if config.mode == "live":
        response = httpx.get(GEOBLOCK_URL, timeout=10)
        response.raise_for_status()
        country, region = assert_geoblock_allowed(response.json())
        print(f"geoblock: allowed country={country} region={region}")

    from py_clob_client_v2.clob_types import AssetType, BalanceAllowanceParams
    client = _client(config)
    client.get_balance_allowance(BalanceAllowanceParams(
        asset_type=AssetType.COLLATERAL, signature_type=config.signature_type))
    print("auth: signer + CLOB credentials accepted; collateral response received")
    if config.mode == "auth":
        return 0

    from py_clob_client_v2 import OrderArgsV2, PartialCreateOrderOptions
    from py_clob_client_v2.clob_types import OrderType
    from py_clob_client_v2.order_builder.constants import BUY

    order_id = ""
    try:
        live_neg_risk = bool(client.get_neg_risk(config.token_id))
        assert_market_routing(config.neg_risk, live_neg_risk)
        order_args = dict(token_id=config.token_id, price=config.price,
                          size=config.size, side=BUY)
        if config.builder_code:
            order_args["builder_code"] = config.builder_code
        response = client.create_and_post_order(
            OrderArgsV2(**order_args),
            options=PartialCreateOrderOptions(neg_risk=config.neg_risk),
            order_type=OrderType.GTC,
            post_only=True,
        )
        order_id = response.get("orderID") or response.get("order_id") or ""
        if not order_id:
            raise RuntimeError("CLOB did not return an order id")
        print("live: post-only order accepted; cancelling immediately")
        cancel_spike_order(client, order_id)
        order_id = ""
        print("live: cancellation accepted")
        return 0
    finally:
        if order_id:
            cancel_spike_order(client, order_id)


def main() -> int:
    return run(OwnerSpikeConfig.from_env(build_parser().parse_args()))


if __name__ == "__main__":
    raise SystemExit(main())
