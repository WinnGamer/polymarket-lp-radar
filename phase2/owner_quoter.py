"""Crash-safe, owner-only single-market quote cycle for Phase 2.

Paper mode remains the default.  Armed mode is deliberately finite: recover,
connect both streams, establish REST heartbeat, sign and pre-register two GTC
orders, batch-post them post-only, hold briefly, cancel, and recover again.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os

from .limits import MAX_FARM_CAPITAL_USD, MAX_FARM_SHARES
from .market_ws import MarketWSClient
from .owner_spike import (
    LIVE_CONFIRMATION,
    OwnerSpikeConfig,
    _client,
    assert_geoblock_allowed,
)
from .quoter import (
    PublicQuoterAPI,
    QuoteLeg,
    QuotePlan,
    QuoterConfig,
    build_plan,
)
from .reconcile import RestReconciler
from .recovery import ClobCancellationAdapter, RecoveryController, RecoveryPolicy
from .store import Phase2Store
from .trading.execution import (
    LiveOrderGateway,
    assert_no_preexisting_open_orders,
)
from .trading.inventory import OwnerInventoryGate
from .trading.quoter import OwnerQuoteCycle
from .trading.session import (
    OwnerQuoteSession,
    PublicPlanSource,
    run_session_until_signal,
)
from .user_ws import (
    UserCredentials,
    UserWSClient,
)

AUTOMATION_CONFIRMATION = "I_ACCEPT_AUTOMATED_QUOTING"


def _spike_config(args: argparse.Namespace) -> OwnerSpikeConfig:
    namespace = argparse.Namespace(mode="auth", token_id="", price=.01,
                                  size=1.0, neg_risk=args.neg_risk)
    return OwnerSpikeConfig.from_env(namespace)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("paper", "armed", "session", "inventory",
                                           "unwind"),
                        default="paper")
    parser.add_argument("--condition-id", default=os.getenv("PHASE2_CONDITION_ID", ""))
    parser.add_argument("--yes-token-id", default=os.getenv("PHASE2_YES_TOKEN_ID", ""))
    parser.add_argument("--no-token-id", default=os.getenv("PHASE2_NO_TOKEN_ID", ""))
    parser.add_argument("--size", type=float, default=MAX_FARM_SHARES)
    parser.add_argument("--max-capital", type=float, default=MAX_FARM_CAPITAL_USD)
    parser.add_argument("--hold-seconds", type=float, default=30)
    parser.add_argument("--max-cycles", type=int, default=3)
    parser.add_argument("--reprice-interval", type=float, default=10)
    parser.add_argument("--reprice-cooldown", type=float, default=2)
    parser.add_argument("--break-even-exit-hold-seconds", type=float,
                        default=float(os.getenv(
                            "PHASE2_BREAK_EVEN_EXIT_HOLD_SEC", "600")))
    parser.add_argument("--neg-risk", action="store_true")
    parser.add_argument("--auto-merge", action="store_true",
                        help="owner-arm exact paired inventory merges")
    parser.add_argument("--max-unwind-loss", type=float, default=1.0)
    parser.add_argument("--database-url", default=os.getenv("PHASE2_DATABASE_URL", ""))
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.mode == "paper":
        return _run(args)
    from app.observability import operational_logs

    with operational_logs(worker=True):
        return _run(args)


def _run(args: argparse.Namespace) -> int:
    config = QuoterConfig(args.condition_id, args.yes_token_id, args.no_token_id,
                          args.size, args.max_capital, args.neg_risk)
    config.validate()
    plan = tops = None
    if args.mode not in {"inventory", "unwind"}:
        api = PublicQuoterAPI()
        try:
            market, compact, books = api.snapshot(config)
            plan, tops = build_plan(config, market, compact, books)
        finally:
            api.close()
    else:
        plan = QuotePlan(args.condition_id, (
            # Prices are deliberately inert: inventory mode never signs orders.
            QuoteLeg("YES", args.yes_token_id, 0.0, 0.0),
            QuoteLeg("NO", args.no_token_id, 0.0, 0.0),
        ), 0.0, 0.0, 0)
    if args.mode == "paper":
        print(json.dumps({
            "mode": "paper", "action": "READY_NO_SIGNING",
            "condition_id": plan.condition_id,
            "capital_usd": round(plan.total_notional, 4),
            "quotes": {leg.outcome: {"price": leg.price, "size": leg.size}
                       for leg in plan.legs},
        }, separators=(",", ":"), sort_keys=True))
        return 0

    if args.mode == "inventory" and not args.auto_merge:
        raise ValueError("inventory mode requires --auto-merge")
    if args.mode == "unwind":
        from .unwind import UNWIND_CONFIRMATION
        if args.auto_merge:
            raise ValueError("unwind mode cannot be combined with --auto-merge")
        if os.getenv("PHASE2_UNWIND_CONFIRMATION", "") != UNWIND_CONFIRMATION:
            raise ValueError("unwind mode requires the maker-only confirmation")

    if os.getenv("PHASE2_LIVE_CONFIRMATION", "") != LIVE_CONFIRMATION:
        raise ValueError("armed mode requires the real-money confirmation")
    if os.getenv("PHASE2_AUTOMATION_CONFIRMATION", "") != AUTOMATION_CONFIRMATION:
        raise ValueError("armed mode requires the automation confirmation")
    if not args.database_url:
        raise ValueError("armed mode requires PHASE2_DATABASE_URL")
    import httpx
    geoblock = httpx.get("https://polymarket.com/api/geoblock", timeout=10)
    geoblock.raise_for_status()
    assert_geoblock_allowed(geoblock.json())

    spike = _spike_config(args)
    spike.validate()
    client = _client(spike)
    credentials = UserCredentials.from_env()
    credentials.validate()
    store = Phase2Store(args.database_url)
    store.create_schema()
    from .ctf import CtfProposalCoordinator
    from .inventory import InventoryCoordinator
    inventory_coordinator = InventoryCoordinator(store)
    ctf_coordinator = CtfProposalCoordinator(store, neg_risk=args.neg_risk)
    merge_executor = None
    if args.auto_merge:
        from py_builder_relayer_client.client import RelayClient
        from py_builder_relayer_client.signer import Signer
        from py_builder_signing_sdk.config import BuilderConfig
        from py_builder_signing_sdk.sdk_types import BuilderApiKeyCreds

        from .inventory_relayer import (
            PairedMergeExecutor,
            PolygonInventorySource,
        )
        required = {
            "PHASE2_BUILDER_API_KEY": os.getenv("PHASE2_BUILDER_API_KEY", ""),
            "PHASE2_BUILDER_SECRET": os.getenv("PHASE2_BUILDER_SECRET", ""),
            "PHASE2_BUILDER_PASSPHRASE": os.getenv(
                "PHASE2_BUILDER_PASSPHRASE", ""),
            "PHASE2_OWNER_EOA": os.getenv("PHASE2_OWNER_EOA", ""),
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            raise ValueError("auto-merge missing config: " + ", ".join(missing))
        builder = BuilderConfig(local_builder_creds=BuilderApiKeyCreds(
            key=required["PHASE2_BUILDER_API_KEY"],
            secret=required["PHASE2_BUILDER_SECRET"],
            passphrase=required["PHASE2_BUILDER_PASSPHRASE"],
        ))
        relayer = RelayClient(
            os.getenv("PHASE2_RELAYER_URL",
                      "https://relayer-v2.polymarket.com"),
            137, private_key=spike.private_key, builder_config=builder,
            rpc_url=os.getenv("PHASE2_RPC_URL", "https://polygon.drpc.org"),
        )
        if (relayer.get_expected_deposit_wallet().lower()
                != spike.deposit_wallet.lower()):
            raise RuntimeError("fail-closed: auto-merge wallet mismatch")
        signer = Signer(spike.private_key, 137)
        source = PolygonInventorySource(
            spike.deposit_wallet, plan.legs[0].token_id,
            plan.legs[1].token_id, neg_risk=args.neg_risk,
            rpc_url=os.getenv("PHASE2_RPC_URL", "https://polygon.drpc.org"),
        )
        merge_executor = PairedMergeExecutor(
            store=store, signer=signer, relayer=relayer,
            inventory_source=source, owner=required["PHASE2_OWNER_EOA"],
            wallet=spike.deposit_wallet, neg_risk=args.neg_risk,
            confirmation=os.getenv("PHASE2_AUTO_MERGE_CONFIRMATION", ""),
            max_merge_shares=float(os.getenv(
                "PHASE2_AUTO_MERGE_MAX_SHARES", "5")),
        )
    reconciler = RestReconciler(client, spike.deposit_wallet, (plan.condition_id,))
    canceller = ClobCancellationAdapter(client)
    recovery = RecoveryController(reconciler, store, canceller, RecoveryPolicy())
    if args.mode == "inventory":
        result = asyncio.run(OwnerInventoryGate(
            store=store, recovery=recovery,
            inventory_coordinator=inventory_coordinator,
            ctf_coordinator=ctf_coordinator,
            merge_executor=merge_executor,
        ).run(plan))
        print(json.dumps(result.__dict__, separators=(",", ":"), sort_keys=True))
        return (0 if result.safe_cleanup
                or result.action == "PULL_MERGE_CONFIRMED_RECONCILE" else 1)
    if args.mode == "unwind":
        from .inventory_relayer import PolygonInventorySource
        from .unwind import (
            LiveUnwindGateway,
            OwnerUnwindCycle,
            PublicUnwindPlanSource,
            UnwindPolicy,
        )
        unwind_policy = UnwindPolicy(
            max_shares=args.size, max_loss_usd=args.max_unwind_loss)
        unwind_source = PublicUnwindPlanSource(
            config, stable_confirmation=os.getenv(
                "PHASE2_UNWIND_CONFIRMATION", ""), policy=unwind_policy)
        try:
            result = asyncio.run(OwnerUnwindCycle(
                store=store, recovery=recovery, reconciler=reconciler,
                canceller=canceller, heartbeat_client=client,
                gateway=LiveUnwindGateway(client),
                inventory_coordinator=inventory_coordinator,
                inventory_source=PolygonInventorySource(
                    spike.deposit_wallet, args.yes_token_id, args.no_token_id,
                    neg_risk=args.neg_risk,
                    rpc_url=os.getenv("PHASE2_RPC_URL",
                                      "https://polygon.drpc.org")),
                plan_source=unwind_source, policy=unwind_policy,
            ).run(condition_id=args.condition_id,
                  yes_token_id=args.yes_token_id,
                  no_token_id=args.no_token_id,
                  hold_sec=args.hold_seconds))
        finally:
            unwind_source.close()
        print(json.dumps(result.__dict__, separators=(",", ":"), sort_keys=True))
        return 0 if result.safe_cleanup else 1
    assert_no_preexisting_open_orders(client)
    plan_source = PublicPlanSource(config) if args.mode == "session" else None
    cycle = OwnerQuoteCycle(
        gateway=LiveOrderGateway(client, neg_risk=args.neg_risk), store=store,
        recovery=recovery, canceller=canceller, heartbeat_client=client,
        market_ws=MarketWSClient(), user_ws=UserWSClient(), credentials=credentials,
        quote_guard=plan_source, reprice_interval=args.reprice_interval,
        break_even_exit_hold_sec=args.break_even_exit_hold_seconds,
        inventory_coordinator=inventory_coordinator,
        ctf_coordinator=ctf_coordinator,
        merge_executor=merge_executor,
    )
    try:
        if args.mode == "session":
            result = asyncio.run(run_session_until_signal(
                OwnerQuoteSession(
                    cycle, plan_source,
                    reprice_cooldown=args.reprice_cooldown),
                session_sec=args.hold_seconds,
                max_cycles=args.max_cycles))
        else:
            result = asyncio.run(cycle.run(
                plan, {name: top.tick for name, top in tops.items()},
                args.hold_seconds))
    finally:
        if plan_source is not None:
            plan_source.close()
    print(json.dumps(result.__dict__, separators=(",", ":"), sort_keys=True))
    return 0 if result.safe_cleanup and not result.action.startswith("KILL_") else 1


if __name__ == "__main__":
    raise SystemExit(main())
