"""Environment wiring for the owner-only hosted session signer."""
from __future__ import annotations

import os


def manager_from_env(owner_chat_id: int):
    """Build a manager without exposing any secret in app/bot.py or logs."""
    from py_builder_relayer_client.client import RelayClient
    from py_builder_relayer_client.signer import Signer
    from py_builder_signing_sdk.config import BuilderConfig
    from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds

    from .session_signer import HostedSessionManager, PolygonSessionSource, SessionKeyVault
    from .store import Phase2Store

    required = {
        "PHASE2_OWNER_PRIVATE_KEY": os.getenv("PHASE2_OWNER_PRIVATE_KEY", ""),
        "PHASE2_OWNER_EOA": os.getenv("PHASE2_OWNER_EOA", ""),
        "PHASE2_DEPOSIT_WALLET": os.getenv("PHASE2_DEPOSIT_WALLET", ""),
        "PHASE2_BUILDER_API_KEY": os.getenv("PHASE2_BUILDER_API_KEY", ""),
        "PHASE2_BUILDER_SECRET": os.getenv("PHASE2_BUILDER_SECRET", ""),
        "PHASE2_BUILDER_PASSPHRASE": os.getenv(
            "PHASE2_BUILDER_PASSPHRASE", ""),
        "PHASE2_SESSION_MASTER_KEY": os.getenv("PHASE2_SESSION_MASTER_KEY", ""),
    }
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise RuntimeError(
            "hosted signer is not configured: " + ", ".join(missing))

    store = Phase2Store(os.getenv(
        "PHASE2_DATABASE_URL",
        "sqlite+pysqlite:////var/lib/lp-radar-paid/phase2.db"))
    store.create_schema()
    owner_signer = Signer(required["PHASE2_OWNER_PRIVATE_KEY"], 137)
    if owner_signer.address().lower() != required["PHASE2_OWNER_EOA"].lower():
        raise RuntimeError("fail-closed: configured Phase 2 owner key mismatch")
    builder = BuilderConfig(local_builder_creds=BuilderApiKeyCreds(
        key=required["PHASE2_BUILDER_API_KEY"],
        secret=required["PHASE2_BUILDER_SECRET"],
        passphrase=required["PHASE2_BUILDER_PASSPHRASE"],
    ))
    relayer = RelayClient(
        os.getenv("PHASE2_RELAYER_URL", "https://relayer-v2.polymarket.com/"),
        137, private_key=required["PHASE2_OWNER_PRIVATE_KEY"],
        builder_config=builder,
        rpc_url=os.getenv("PHASE2_POLYGON_RPC_URL", "https://polygon.drpc.org"))
    return HostedSessionManager(
        owner_chat_id=owner_chat_id,
        owner_address=required["PHASE2_OWNER_EOA"],
        wallet_address=required["PHASE2_DEPOSIT_WALLET"],
        store=store,
        vault=SessionKeyVault(required["PHASE2_SESSION_MASTER_KEY"]),
        chain=PolygonSessionSource(os.getenv(
            "PHASE2_POLYGON_RPC_URL", "https://polygon.drpc.org")),
        owner_signer=owner_signer, relayer=relayer,
    )


def clob_preflight_from_env(manager):
    from .session_clob import build_session_clob_client, clob_preflight

    required = {
        "PHASE2_CLOB_API_KEY": os.getenv("PHASE2_CLOB_API_KEY", ""),
        "PHASE2_CLOB_SECRET": os.getenv("PHASE2_CLOB_SECRET", ""),
        "PHASE2_CLOB_PASSPHRASE": os.getenv("PHASE2_CLOB_PASSPHRASE", ""),
    }
    missing = [key for key, value in required.items() if not value]
    if missing:
        raise RuntimeError("CLOB preflight is not configured: " + ", ".join(missing))
    row = manager.store.get_session_signer(manager.owner_chat_id)
    if row is None:
        raise RuntimeError("generate a session signer first")
    client = build_session_clob_client(
        manager,
        host=os.getenv("PHASE2_CLOB_HOST", "https://clob.polymarket.com"),
        api_key=required["PHASE2_CLOB_API_KEY"],
        api_secret=required["PHASE2_CLOB_SECRET"],
        api_passphrase=required["PHASE2_CLOB_PASSPHRASE"],
        builder_code=os.getenv("PHASE2_BUILDER_CODE", ""),
    )
    return clob_preflight(
        client, expected_signer=str(row["signer_address"]),
        expected_wallet=str(row["wallet_address"]))
