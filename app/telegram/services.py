"""Lazy owner clients and durable ledger access."""

from __future__ import annotations

from telegram.ext import (
    ContextTypes,
)

from .. import config
from ..polymarket import Polymarket
from ..scanner import (
    scan_rated,
)


def _farm_controller(ctx: ContextTypes.DEFAULT_TYPE):
    """Lazily construct the owner-only local-signer farm process controller."""
    controller = ctx.application.bot_data.get("phase2_farm_controller")
    if controller is not None:
        return controller
    from phase2.trading.controller import FarmMetrics, OwnerFarmController

    async def metrics(condition_id: str) -> FarmMetrics:
        pm: Polymarket = ctx.application.bot_data["pm"]
        opportunities = await scan_rated(pm)
        current = next((item for item in opportunities if item.condition_id == condition_id), None)
        if current is None:
            return FarmMetrics(False, 0, 0, "reward market is no longer active")
        eligible = current.rating >= 52 and current.est_daily >= config.MIN_PAYOUT_PER_DAY
        return FarmMetrics(
            eligible,
            current.rating,
            current.est_daily,
            "market fell below the base LP safety floor" if not eligible else "",
        )

    controller = OwnerFarmController(metrics)
    ctx.application.bot_data["phase2_farm_controller"] = controller
    return controller


def _reward_telemetry(ctx: ContextTypes.DEFAULT_TYPE):
    """Lazy, read-only reward client using the existing owner CLOB auth."""
    service = ctx.application.bot_data.get("phase2_reward_telemetry")
    if service is None:
        import argparse

        from phase2.owner_spike import OwnerSpikeConfig, _client
        from phase2.rewards import RewardTelemetryClient

        store = _phase2_store(ctx)
        # Reward telemetry is read-only, but uses the same authenticated CLOB
        # client configuration as the owner quoter.  ``from_env`` also needs
        # the command-mode fields that are irrelevant to this request.
        spike_args = argparse.Namespace(
            mode="auth", token_id="", price=0.01, size=1.0, neg_risk=False
        )
        service = RewardTelemetryClient(_client(OwnerSpikeConfig.from_env(spike_args)), store)
        ctx.application.bot_data["phase2_reward_telemetry"] = service
    return service


def _phase2_store(ctx: ContextTypes.DEFAULT_TYPE):
    """Return the durable Phase 2 ledger without exposing signer material."""
    store = ctx.application.bot_data.get("phase2_store")
    if store is None:
        import os

        from phase2.store import Phase2Store

        store = Phase2Store(os.environ["PHASE2_DATABASE_URL"])
        store.create_schema()
        ctx.application.bot_data["phase2_store"] = store
    return store
